import logging
import uuid
from typing import Any

from fastapi import HTTPException
from sqlalchemy import func, select, text
from sqlalchemy import update as sa_update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import noload, selectinload

logger = logging.getLogger(__name__)

from datetime import UTC, datetime

from app.core.base_manager import BaseManager
from app.models.project import ProjectMember
from app.models.sprint import Sprint
from app.models.task import Comment, Task, TaskDependency
from app.modules.tasks.schemas import TaskCreate, TaskUpdate


def _utc(value):
    from datetime import datetime

    if isinstance(value, datetime) and value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


class TaskManager(BaseManager[Task, TaskCreate, TaskUpdate]):
    async def _check_refs(
        self,
        db: AsyncSession,
        project_id: uuid.UUID,
        workspace_id: uuid.UUID | None,
        sprint_id: uuid.UUID | None = None,
        epic_id: uuid.UUID | None = None,
        assignee_id: uuid.UUID | None = None,
        phase_id: uuid.UUID | None = None,
    ) -> None:
        """Sprints, epics, phases and assignees must belong to the task's project."""
        if phase_id:
            from app.models.phase import ProjectPhase

            phase = await db.get(ProjectPhase, phase_id)
            if not phase or phase.project_id != project_id:
                raise HTTPException(status_code=400, detail="task.error_invalid_phase")
        if sprint_id:
            sprint = await db.get(Sprint, sprint_id)
            if not sprint or sprint.is_deleted or sprint.project_id != project_id:
                raise HTTPException(status_code=400, detail="task.error_invalid_sprint")
        if epic_id:
            from app.models.epic import Epic

            epic = await db.get(Epic, epic_id)
            same_scope = epic and (
                epic.project_id == project_id
                or (epic.project_id is None and epic.workspace_id == workspace_id)
            )
            if not same_scope or getattr(epic, "is_deleted", False):
                raise HTTPException(status_code=400, detail="task.error_invalid_epic")
        if assignee_id:
            member = await db.scalar(
                select(ProjectMember.user_id).where(
                    ProjectMember.project_id == project_id,
                    ProjectMember.user_id == assignee_id,
                    ProjectMember.is_deleted.is_(False),
                )
            )
            if not member:
                raise HTTPException(
                    status_code=400, detail="task.error_assignee_not_member"
                )

    async def _get_live_task(
        self,
        db: AsyncSession,
        task_id: uuid.UUID,
        project_id: uuid.UUID,
        error: str,
        status_code: int = 400,
    ) -> Task:
        """A task that exists, is not deleted and belongs to the given project."""
        other = await db.get(Task, task_id)
        if not other or other.is_deleted or other.project_id != project_id:
            raise HTTPException(status_code=status_code, detail=error)
        return other

    async def _apply_parent_change(
        self,
        db: AsyncSession,
        task: Task,
        update_data: dict[str, Any],
        new_deadline,
    ) -> dict[str, Any]:
        """
        Validate moving a task under another one (or out of it with None).
        An attached task follows its parent's sprint and epic unless the same
        update sets them.
        """
        parent_id = update_data["parent_task_id"]
        if parent_id is None:
            return update_data
        if parent_id == task.id:
            raise HTTPException(status_code=400, detail="task.cannot_parent_itself")

        parent = await self._get_live_task(
            db, parent_id, task.project_id, "task.parent_not_found", status_code=404
        )
        if parent.parent_task_id:
            raise HTTPException(status_code=400, detail="task.subtask_depth_limit")
        if update_data.get("type", task.type) == "story":
            raise HTTPException(status_code=400, detail="task.story_cannot_be_subtask")
        has_children = await db.scalar(
            select(Task.id)
            .where(Task.parent_task_id == task.id, Task.is_deleted.is_(False))
            .limit(1)
        )
        if has_children:
            raise HTTPException(status_code=400, detail="task.has_subtasks")
        if (
            new_deadline
            and parent.deadline
            and _utc(new_deadline) > _utc(parent.deadline)
        ):
            raise HTTPException(
                status_code=400,
                detail="task.error_subtask_deadline_later_than_parent",
            )

        update_data.setdefault("sprint_id", parent.sprint_id)
        update_data.setdefault("epic_id", parent.epic_id)
        return update_data

    async def get_by_id(self, db: AsyncSession, task_id: uuid.UUID) -> Task | None:
        """
        Task details: loads subtasks, dependencies and dependent_tasks.
        Used by TaskDetailModal.
        """
        query = (
            select(Task)
            .options(
                selectinload(Task.subtasks),
                selectinload(Task.dependencies),
                selectinload(Task.dependent_tasks),
            )
            .where(Task.id == task_id, Task.is_deleted.is_(False))
        )
        result = await db.execute(query)
        task = result.scalars().first()
        if task:
            # Post-filter: drop soft-deleted subtasks
            # selectinload does not filter is_deleted on relationships
            task.subtasks = [s for s in task.subtasks if not s.is_deleted]
        return task

    async def get_tasks_by_project(
        self, db: AsyncSession, project_id: uuid.UUID
    ) -> list[Task]:
        """
        Tasks for the Kanban board.
        Only loads subtasks (needed for the progress bar), NOT dependencies,
        since the board does not show them (avoids 2 needless queries).
        """
        query = (
            select(Task)
            .options(
                selectinload(Task.subtasks),
                noload(Task.dependencies),
                noload(Task.dependent_tasks),
            )
            .where(Task.project_id == project_id, Task.is_deleted.is_(False))
            .order_by(Task.position.asc().nulls_last(), Task.created_at.desc())
        )
        result = await db.execute(query)
        tasks = list(result.scalars().all())

        # Post-filter: drop soft-deleted subtasks from the nested array
        # e.g. an AI breakdown soft-deletes old subtasks; they must not count in the progress bar
        for task in tasks:
            task.subtasks = [s for s in task.subtasks if not s.is_deleted]

        return tasks

    async def create_task(
        self, db: AsyncSession, obj_in: TaskCreate, creator_id: uuid.UUID
    ) -> Task:
        if obj_in.type == "story" and obj_in.parent_task_id:
            raise HTTPException(status_code=400, detail="task.story_cannot_be_subtask")

        max_pos_query = select(func.max(Task.position)).where(
            Task.project_id == obj_in.project_id,
            Task.status == obj_in.status,
            Task.is_deleted.is_(False),
        )
        max_pos_result = await db.execute(max_pos_query)
        max_pos = max_pos_result.scalar() or 0

        if obj_in.parent_task_id:
            parent_task = await self._get_live_task(
                db,
                obj_in.parent_task_id,
                obj_in.project_id,
                "task.parent_not_found",
                status_code=404,
            )
            if parent_task.parent_task_id:
                raise HTTPException(status_code=400, detail="task.subtask_depth_limit")
            # a new subtask lands in its parent's epic and sprint unless told otherwise
            if obj_in.epic_id is None:
                obj_in.epic_id = parent_task.epic_id
            if obj_in.sprint_id is None:
                obj_in.sprint_id = parent_task.sprint_id
            if obj_in.phase_id is None:
                obj_in.phase_id = parent_task.phase_id

        from app.models.project import Project

        project = await db.get(Project, obj_in.project_id)
        workspace_id = project.workspace_id if project else None
        if obj_in.assignee_id is None and workspace_id:
            obj_in.assignee_id = await self._personal_owner(
                db, workspace_id, obj_in.project_id
            )
        await self._check_refs(
            db,
            obj_in.project_id,
            workspace_id,
            sprint_id=obj_in.sprint_id,
            epic_id=obj_in.epic_id,
            assignee_id=obj_in.assignee_id,
            phase_id=obj_in.phase_id,
        )

        task = Task(
            **obj_in.model_dump(),
            workspace_id=workspace_id,
            created_by=creator_id,
            position=max_pos + 1,
            # the board can create a task straight in the Done column
            completed_at=datetime.now(UTC) if obj_in.status == "done" else None,
        )

        # Check subtask deadline against parent
        if task.parent_task_id and task.deadline:
            parent_task = await db.get(Task, task.parent_task_id)
            if (
                parent_task
                and parent_task.deadline
                and _utc(task.deadline) > _utc(parent_task.deadline)
            ):
                raise HTTPException(
                    status_code=400, detail="task.error_subtask_deadline"
                )

        db.add(task)
        await db.flush()
        return task

    async def _personal_owner(
        self, db: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID
    ) -> uuid.UUID | None:
        """
        Who a new task in a personal workspace belongs to: its owner, the only
        person there (members turned off). None anywhere else, or when the owner
        is not a member of the project (the assignee check would refuse it).
        """
        from app.models.workspace import Workspace
        from app.modules.workspaces.features import feature_on

        workspace = await db.get(Workspace, workspace_id)
        if (
            workspace is None
            or workspace.type != "personal"
            or feature_on(workspace, "enable_members")
        ):
            return None
        is_member = await db.scalar(
            select(ProjectMember.user_id).where(
                ProjectMember.project_id == project_id,
                ProjectMember.user_id == workspace.owner_id,
                ProjectMember.is_deleted.is_(False),
            )
        )
        return workspace.owner_id if is_member else None

    async def update(
        self,
        db: AsyncSession,
        *,
        db_obj: Task,
        obj_in: TaskUpdate | dict[str, Any],
    ) -> Task:
        # The new deadline if it is being updated
        new_deadline = None
        if isinstance(obj_in, dict):
            update_data = obj_in
        else:
            update_data = obj_in.model_dump(exclude_unset=True)
        new_deadline = update_data.get("deadline", db_obj.deadline)

        parent_changes = "parent_task_id" in update_data
        if update_data.get("type") == "story" and update_data.get(
            "parent_task_id", db_obj.parent_task_id
        ):
            raise HTTPException(status_code=400, detail="task.story_cannot_be_subtask")

        if parent_changes:
            update_data = await self._apply_parent_change(
                db, db_obj, dict(update_data), new_deadline
            )
            obj_in = update_data

        # 1. Rule: a subtask's deadline cannot be later than its parent's
        # (a new parent is already checked in _apply_parent_change)
        if db_obj.parent_task_id and new_deadline and not parent_changes:
            parent_task = await db.get(Task, db_obj.parent_task_id)
            if (
                parent_task
                and parent_task.deadline
                and _utc(new_deadline) > _utc(parent_task.deadline)
            ):
                raise HTTPException(
                    status_code=400,
                    detail="task.error_subtask_deadline_later_than_parent",
                )

        # 2. Rule: a parent's deadline cannot be earlier than any subtask's
        if new_deadline:
            subtasks_query = select(Task.deadline).where(
                Task.parent_task_id == db_obj.id,
                Task.deadline.isnot(None),
                Task.is_deleted.is_(False),
            )
            subtasks_res = await db.execute(subtasks_query)
            for st_deadline in subtasks_res.scalars():
                if _utc(new_deadline) < _utc(st_deadline):
                    raise HTTPException(
                        status_code=400, detail="task.error_subtask_deadline"
                    )
            else:
                # Parent deadline must not be earlier than any subtask deadline
                subtasks_result = await db.execute(
                    select(Task).where(
                        Task.parent_task_id == db_obj.id,
                        Task.is_deleted.is_(False),
                        Task.deadline.is_not(None),
                    )
                )
                subtasks = subtasks_result.scalars().all()
                for sub in subtasks:
                    if sub.deadline and new_deadline < sub.deadline:
                        raise HTTPException(
                            status_code=400,
                            detail="task.error_parent_deadline_before_subtask",
                        )

        # ── Cascade sprint_id & epic_id → subtasks ──────────────────────────────
        # When a parent moves to another sprint/epic, its subtasks follow.
        _UNCHANGED = object()
        new_sprint_id = _UNCHANGED
        new_epic_id = _UNCHANGED
        new_phase_id = _UNCHANGED
        if isinstance(obj_in, dict):
            if "sprint_id" in obj_in:
                new_sprint_id = obj_in["sprint_id"]
            if "epic_id" in obj_in:
                new_epic_id = obj_in["epic_id"]
            if "phase_id" in obj_in:
                new_phase_id = obj_in["phase_id"]
        else:
            _dump = obj_in.model_dump(exclude_unset=True)
            if "sprint_id" in _dump:
                new_sprint_id = _dump["sprint_id"]
            if "epic_id" in _dump:
                new_epic_id = _dump["epic_id"]
            if "phase_id" in _dump:
                new_phase_id = _dump["phase_id"]

        await self._check_refs(
            db,
            db_obj.project_id,
            db_obj.workspace_id,
            sprint_id=None if new_sprint_id is _UNCHANGED else new_sprint_id,
            epic_id=None if new_epic_id is _UNCHANGED else new_epic_id,
            phase_id=None if new_phase_id is _UNCHANGED else new_phase_id,
        )

        if new_sprint_id is not _UNCHANGED and new_sprint_id != db_obj.sprint_id:
            await db.execute(
                sa_update(Task)
                .where(Task.parent_task_id == db_obj.id, Task.is_deleted.is_(False))
                .values(sprint_id=new_sprint_id)
            )

        if new_phase_id is not _UNCHANGED and new_phase_id != db_obj.phase_id:
            await db.execute(
                sa_update(Task)
                .where(Task.parent_task_id == db_obj.id, Task.is_deleted.is_(False))
                .values(phase_id=new_phase_id)
            )

        if new_epic_id is not _UNCHANGED and new_epic_id != db_obj.epic_id:
            await db.execute(
                sa_update(Task)
                .where(Task.parent_task_id == db_obj.id, Task.is_deleted.is_(False))
                .values(epic_id=new_epic_id)
            )

        return await super().update(db, db_obj=db_obj, obj_in=obj_in)

    async def soft_delete(
        self, db: AsyncSession, task: Task, user_id: uuid.UUID
    ) -> None:
        """Delete a task and its sub-tasks (restorable). They stop blocking or
        depending on other tasks: their dependency links are removed."""
        from datetime import datetime

        from sqlalchemy import delete as sa_delete
        from sqlalchemy import or_

        now = datetime.now(UTC)
        subtask_ids = (
            (
                await db.execute(
                    select(Task.id).where(
                        Task.parent_task_id == task.id, Task.is_deleted.is_(False)
                    )
                )
            )
            .scalars()
            .all()
        )
        removed_ids = [task.id, *subtask_ids]
        await db.execute(
            sa_delete(TaskDependency).where(
                or_(
                    TaskDependency.task_id.in_(removed_ids),
                    TaskDependency.depends_on_id.in_(removed_ids),
                )
            )
        )
        task.is_deleted = True
        task.deleted_at = now
        task.deleted_by = user_id
        await db.execute(
            sa_update(Task)
            .where(Task.parent_task_id == task.id, Task.is_deleted.is_(False))
            .values(is_deleted=True, deleted_at=now, deleted_by=user_id)
        )
        await db.flush()

    async def update_status(
        self, db: AsyncSession, task: Task, new_status: str, override: bool = False
    ) -> Task:
        if new_status == "done":
            subtasks_query = select(Task).where(
                Task.parent_task_id == task.id,
                Task.status != "done",
                Task.is_deleted.is_(False),
            )
            subtasks = (await db.execute(subtasks_query)).scalars().all()
            if subtasks:
                raise HTTPException(
                    status_code=400, detail="task.error_subtasks_not_done"
                )
        elif new_status == "in_progress" and not override:
            deps_query = (
                select(Task)
                .join(TaskDependency, Task.id == TaskDependency.depends_on_id)
                .where(
                    TaskDependency.task_id == task.id,
                    Task.status != "done",
                    Task.is_deleted.is_(False),
                )
            )
            unfinished_deps = (await db.execute(deps_query)).scalars().all()
            if unfinished_deps:
                raise HTTPException(
                    status_code=400, detail="task.error_dependencies_not_done"
                )

        # Moving the parent moves the children (cascade status to subtasks)
        if new_status in ["in_progress", "review"]:
            subtasks_query = select(Task).where(
                Task.parent_task_id == task.id, Task.is_deleted.is_(False)
            )
            subtasks = (await db.execute(subtasks_query)).scalars().all()
            for sub in subtasks:
                if new_status == "in_progress" and sub.status == "todo":
                    sub.status = "in_progress"
                elif new_status == "review" and sub.status in ["todo", "in_progress"]:
                    sub.status = "review"

        # every status change goes through here (people, rules, the AI), so
        # this is the one place that records when a task was finished
        if new_status == "done" and task.status != "done":
            task.completed_at = datetime.now(UTC)
        elif new_status != "done":
            task.completed_at = None
        task.status = new_status
        return task

    async def update_position(
        self,
        db: AsyncSession,
        task: Task,
        new_status: str,
        insert_after_id: uuid.UUID | None = None,
        override: bool = False,
    ) -> Task:
        # When the column changes, update the status and cascade
        # (dependency rules apply unless the caller is allowed to override)
        if task.status != new_status:
            await self.update_status(db, task, new_status, override=override)

        # Reorder positions
        tasks_in_col_query = (
            select(Task)
            .where(
                Task.project_id == task.project_id,
                Task.status == new_status,
                Task.parent_task_id.is_(None),
                Task.is_deleted.is_(False),
            )
            .order_by(Task.position.asc().nulls_last(), Task.created_at.desc())
        )

        tasks_in_col = list((await db.execute(tasks_in_col_query)).scalars().all())

        if task in tasks_in_col:
            tasks_in_col.remove(task)

        insert_idx = 0
        if insert_after_id:
            for i, t in enumerate(tasks_in_col):
                if t.id == insert_after_id:
                    insert_idx = i + 1
                    break

        tasks_in_col.insert(insert_idx, task)

        # Renumber the positions
        for idx, t in enumerate(tasks_in_col):
            t.position = idx + 1

        return task

    async def check_circular_dependency(
        self, db: AsyncSession, task_id: uuid.UUID, depends_on_id: uuid.UUID
    ) -> bool:
        """
        Check if adding a dependency: task_id -> depends_on_id
        would create a cycle. Optimized using PostgreSQL Recursive CTE
        to avoid N+1 query problem.
        """
        query = text("""
            WITH RECURSIVE deps AS (
                SELECT depends_on_id FROM task_dependencies WHERE task_id = :start_id
                UNION
                SELECT td.depends_on_id 
                FROM task_dependencies td
                INNER JOIN deps d ON d.depends_on_id = td.task_id
            )
            SELECT 1 FROM deps WHERE depends_on_id = :target_id LIMIT 1;
        """)

        try:
            res = await db.execute(
                query, {"start_id": str(depends_on_id), "target_id": str(task_id)}
            )
            return res.scalar() is not None
        except (TimeoutError, OperationalError):
            logger.exception("DB Timeout or Error in check_circular_dependency")
            raise HTTPException(status_code=503, detail="server.db_unavailable")

    async def check_and_unblock_dependents(
        self, db: AsyncSession, completed_task_id: uuid.UUID
    ) -> list[Task]:
        """
        Scan the tasks that depend on the task that was just completed.
        Those no longer blocked by any other task
        are returned so that an unblocked event can be emitted.
        """
        dependent_query = (
            select(Task)
            .join(TaskDependency, Task.id == TaskDependency.task_id)
            .where(TaskDependency.depends_on_id == completed_task_id)
            .where(Task.status != "done", Task.is_deleted.is_(False))
        )
        dependent_tasks = (await db.execute(dependent_query)).scalars().all()

        unblocked_tasks = []
        for d_task in dependent_tasks:
            unfinished_deps_query = (
                select(Task.id)
                .join(TaskDependency, Task.id == TaskDependency.depends_on_id)
                .where(TaskDependency.task_id == d_task.id)
                .where(Task.status != "done", Task.is_deleted.is_(False))
                .limit(1)
            )
            is_blocked = (await db.execute(unfinished_deps_query)).scalar()
            if not is_blocked:
                unblocked_tasks.append(d_task)

        return unblocked_tasks

    async def get_impacted_descendants(
        self, db: AsyncSession, task_id: uuid.UUID
    ) -> list[Task]:
        query = text("""
            WITH RECURSIVE deps AS (
                SELECT task_id FROM task_dependencies WHERE depends_on_id = :start_id
                UNION
                SELECT td.task_id 
                FROM task_dependencies td
                INNER JOIN deps d ON d.task_id = td.depends_on_id
            )
            SELECT task_id FROM deps;
        """)
        try:
            res = await db.execute(query, {"start_id": str(task_id)})
            descendant_ids = [row[0] for row in res.all()]
        except (TimeoutError, OperationalError):
            logger.exception("DB Timeout or Error in get_impacted_descendants")
            return []
        if not descendant_ids:
            return []

        tasks_query = select(Task).where(
            Task.id.in_(descendant_ids),
            Task.status != "done",
            Task.deadline.isnot(None),
            Task.is_deleted.is_(False),
        )
        tasks = (await db.execute(tasks_query)).scalars().all()
        return list(tasks)

    async def cascade_deadlines(
        self, db: AsyncSession, task_id: uuid.UUID, delta_days: int
    ) -> int:
        descendants = await self.get_impacted_descendants(db, task_id)
        if not descendants:
            return 0

        from datetime import timedelta

        count = 0
        for task in descendants:
            if task.deadline:
                task.deadline = task.deadline + timedelta(days=delta_days)
                count += 1
        return count

    async def add_dependency(
        self, db: AsyncSession, task: Task, depends_on_id: uuid.UUID
    ) -> TaskDependency:
        if task.id == depends_on_id:
            raise HTTPException(status_code=400, detail="task.error_self_dependency")
        await self._get_live_task(
            db, depends_on_id, task.project_id, "task.error_invalid_dependency"
        )
        is_circular = await self.check_circular_dependency(db, task.id, depends_on_id)
        if is_circular:
            raise HTTPException(
                status_code=400, detail="task.error_circular_dependency"
            )
        if await self._dependency_exists(db, task.id, depends_on_id):
            raise HTTPException(status_code=409, detail="task.error_dependency_exists")
        dep = TaskDependency(task_id=task.id, depends_on_id=depends_on_id)
        db.add(dep)
        return dep

    async def _dependency_exists(
        self, db: AsyncSession, task_id: uuid.UUID, depends_on_id: uuid.UUID
    ) -> bool:
        found = await db.scalar(
            select(TaskDependency.task_id).where(
                TaskDependency.task_id == task_id,
                TaskDependency.depends_on_id == depends_on_id,
            )
        )
        return found is not None

    async def remove_dependency(
        self, db: AsyncSession, task: Task, depends_on_id: uuid.UUID
    ) -> None:
        query = select(TaskDependency).where(
            TaskDependency.task_id == task.id,
            TaskDependency.depends_on_id == depends_on_id,
        )
        dep = (await db.execute(query)).scalars().first()
        if dep:
            await db.delete(dep)

    async def assign_task(
        self, db: AsyncSession, task: Task, assignee_id: uuid.UUID
    ) -> Task:
        member_query = select(ProjectMember).where(
            ProjectMember.project_id == task.project_id,
            ProjectMember.user_id == assignee_id,
            ProjectMember.is_deleted.is_(False),
        )
        is_member = (await db.execute(member_query)).scalars().first()
        if not is_member:
            raise HTTPException(
                status_code=400, detail="task.error_assignee_not_member"
            )
        task.assignee_id = assignee_id
        return task

    async def add_comment(
        self, db: AsyncSession, task_id: uuid.UUID, user_id: uuid.UUID, content: str
    ) -> Comment:
        comment = Comment(task_id=task_id, user_id=user_id, content=content)
        db.add(comment)
        await db.flush()
        return comment

    async def get_comments(self, db: AsyncSession, task_id: uuid.UUID) -> list[Comment]:
        query = (
            select(Comment)
            .where(Comment.task_id == task_id)
            .order_by(Comment.created_at.asc())
        )
        result = await db.execute(query)
        return list(result.scalars().all())


task_manager = TaskManager(Task)
