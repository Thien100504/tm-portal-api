import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.user import User
from app.modules.auth import schemas
from app.modules.auth.dependencies import get_current_active_user
from app.modules.auth.manager import user_manager
from app.modules.auth.security import verify_password
from app.modules.auth.router import verify_google_credential

router = APIRouter(prefix="/users", tags=["users"])


@router.get("/search", response_model=list[schemas.UserSearchResult])
async def search_users(
    q: str = Query(..., min_length=2, max_length=100),
    workspace_id: uuid.UUID | None = Query(None),
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_active_user),
):
    """Search, by email or name, the people who share a team workspace with
    the caller (its owner or members). It is not a directory of every account.

    workspace_id narrows it to that one workspace (the project's, when adding
    members: only its people can be added); a workspace the caller is not in
    gives nobody."""
    return await user_manager.search_users(db, q, current_user.id, workspace_id)


@router.get("/me", response_model=schemas.MeResponse)
async def read_users_me(current_user: User = Depends(get_current_active_user)):
    """
    Get the currently logged-in User.
    """
    return current_user


@router.put("/me", response_model=schemas.MeResponse)
async def update_users_me(
    user_in: schemas.UserUpdate,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_active_user),
):
    """
    Update the currently logged-in User (name, password, etc.)

    Changing the password of an account that has one needs the current password
    (a stolen session alone cannot take the account over), and signs out every
    session, this one included: the page asks the user to sign in again.
    """
    if user_in.password and current_user.password_hash:
        if not user_in.current_password or not verify_password(
            user_in.current_password, current_user.password_hash
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="auth.current_password_invalid",
            )
    updated_user = await user_manager.update(db, db_obj=current_user, obj_in=user_in)
    return updated_user


@router.post("/me/google", response_model=schemas.MeResponse)
async def link_google(
    body: schemas.GoogleCredential,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_active_user),
):
    """
    Link a Google account to the signed-in user, so "Sign in with Google" works
    for an account made with email and password. The Google account may use
    another email: the user proves both by being signed in and choosing it.
    """
    ident = await verify_google_credential(body.credential)
    if current_user.google_sub == ident.sub:
        return current_user  # already linked to this one
    if current_user.google_sub:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="auth.google_account_mismatch"
        )
    owner = await user_manager.get_by_google_sub(db, ident.sub)
    if owner is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="auth.google_already_linked"
        )
    current_user.google_sub = ident.sub
    if not current_user.avatar_url and ident.picture:
        current_user.avatar_url = ident.picture
    await db.commit()
    await db.refresh(current_user)
    return current_user


@router.delete("/me/google", response_model=schemas.MeResponse)
async def unlink_google(
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_active_user),
):
    """Unlink Google. Needs a password first, or the account could not sign in."""
    if not current_user.password_hash:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="auth.google_unlink_needs_password",
        )
    current_user.google_sub = None
    await db.commit()
    await db.refresh(current_user)
    return current_user
