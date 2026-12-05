from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

from app.modules.auth.schemas import check_password_strength


class AdminUserResponse(BaseModel):
    id: UUID
    email: str
    full_name: str
    system_role: str
    is_active: bool
    created_at: datetime
    avatar_url: str | None = None

    model_config = ConfigDict(from_attributes=True)


class AdminUserUpdate(BaseModel):
    full_name: str | None = None
    email: EmailStr | None = None


class WorkspaceAdminResponse(BaseModel):
    id: UUID
    name: str
    type: str
    owner_name: str
    owner_email: str
    projects_count: int
    tasks_count: int
    members_count: int
    owner_id: UUID | None = None
    # the owner's only live personal workspace: cannot be archived or deleted
    is_last_personal: bool = False
    archived_at: datetime | None = None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class AdminAuditLogResponse(BaseModel):
    id: UUID
    actor_id: UUID | None = None
    actor_email: str
    action: str
    target_type: str
    target_id: UUID | None = None
    target_label: str
    details: dict
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class AdminAuditLogPage(BaseModel):
    items: list[AdminAuditLogResponse]
    total: int


class AdminPerson(BaseModel):
    id: UUID
    full_name: str
    email: str
    role: str
    is_active: bool


class AdminWorkspaceProject(BaseModel):
    id: UUID
    name: str
    status: str
    methodology: str
    tasks_count: int
    created_at: datetime


class AdminWorkspaceDetail(BaseModel):
    id: UUID
    name: str
    type: str
    archived_at: datetime | None = None
    created_at: datetime
    owner: AdminPerson | None = None
    members: list[AdminPerson]
    projects: list[AdminWorkspaceProject]


class AdminProjectResponse(BaseModel):
    id: UUID
    name: str
    status: str
    methodology: str
    workspace_id: UUID | None = None
    workspace_name: str
    workspace_archived: bool
    owner_name: str
    owner_email: str
    tasks_done: int
    tasks_count: int
    created_at: datetime


class AdminWorkspaceTransfer(BaseModel):
    user_id: UUID


class AdminUserPage(BaseModel):
    items: list[AdminUserResponse]
    total: int


class AdminWorkspacePage(BaseModel):
    items: list[WorkspaceAdminResponse]
    total: int


class AdminProjectPage(BaseModel):
    items: list[AdminProjectResponse]
    total: int


class AdminPasswordReset(BaseModel):
    """A password set by an admin follows the sign-up rules (it allowed 6
    characters and no other check)."""

    new_password: str = Field(..., min_length=8, max_length=128)

    @field_validator("new_password")
    @classmethod
    def _strong(cls, v: str) -> str:
        return check_password_strength(v)
