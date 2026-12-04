"""User management endpoints (admin or audit role required).

UX CONTRACT: User management endpoints are consumed by the web frontend:
  - web/src/app/admin/users/page.tsx (user list, create, edit, deactivate, password reset)
  Changes to response shapes, attribute names, or status codes here MUST be
  matched by corresponding updates to that frontend page.
"""

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from terrapod.api.dependencies import AuthenticatedUser, require_admin, require_admin_or_audit
from terrapod.api.pagination import build_meta
from terrapod.api.serialization import rfc3339
from terrapod.auth.passwords import hash_password, validate_password_strength
from terrapod.auth.sessions import revoke_all_user_sessions
from terrapod.db.models import (
    PlatformRoleAssignment,
    RoleAssignment,
    User,
)
from terrapod.db.session import get_db
from terrapod.logging_config import get_logger
from terrapod.services.role_change_propagation import invalidate_token_roles

logger = get_logger(__name__)

router = APIRouter(tags=["users"])


def _format_timestamp(dt) -> str | None:  # type: ignore[no-untyped-def]
    """Delegates to the one canonical producer (rule 10); keeps the `None` convention."""
    return rfc3339(dt)


def _user_to_jsonapi(user: User) -> dict:
    """Serialize a User to JSON:API format."""
    return {
        "id": user.email,
        "type": "users",
        "attributes": {
            "email": user.email,
            "display-name": user.display_name,
            "is-active": user.is_active,
            "has-password": user.password_hash is not None,
            "last-login-at": _format_timestamp(user.last_login_at),
            "created-at": _format_timestamp(user.created_at),
            "updated-at": _format_timestamp(user.updated_at),
        },
    }


class UserCreateAttributes(BaseModel):
    """Attributes for creating a user."""

    model_config = ConfigDict(populate_by_name=True)

    email: str
    password: str | None = None
    display_name: str | None = Field(None, alias="display-name")


class UserCreateData(BaseModel):
    type: str = "users"
    attributes: UserCreateAttributes


class UserCreateRequest(BaseModel):
    data: UserCreateData


@router.post("/users", status_code=status.HTTP_201_CREATED)
async def create_user(
    body: UserCreateRequest,
    user: AuthenticatedUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Create a new local user (admin only)."""
    attrs = body.data.attributes
    email = attrs.email.strip().lower()

    if not email or "@" not in email:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="A valid email address is required",
        )

    # Check duplicate
    existing = await db.execute(select(User).where(User.email == email))
    if existing.scalar_one_or_none() is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"User with email '{email}' already exists",
        )

    # Validate and hash password if provided
    pw_hash = None
    if attrs.password:
        try:
            validate_password_strength(attrs.password, [email])
        except ValueError as e:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=str(e),
            ) from None
        pw_hash = await hash_password(attrs.password)

    new_user = User(
        email=email,
        display_name=attrs.display_name,
        password_hash=pw_hash,
    )
    db.add(new_user)
    await db.commit()
    await db.refresh(new_user)
    logger.info("Created user", target_email=email, by=user.email)
    return {"data": _user_to_jsonapi(new_user)}


@router.get("/users")
async def list_users(
    user: AuthenticatedUser = Depends(require_admin_or_audit),
    db: AsyncSession = Depends(get_db),
    filter_email: str | None = Query(None, alias="filter[email]"),
    page_number: int = Query(1, alias="page[number]", ge=1),
    page_size: int = Query(20, alias="page[size]", ge=1, le=100),
) -> dict:
    """List users."""
    stmt = select(User)
    count_stmt = select(func.count()).select_from(User)

    if filter_email:
        stmt = stmt.where(User.email.ilike(f"%{filter_email}%"))
        count_stmt = count_stmt.where(User.email.ilike(f"%{filter_email}%"))

    # Count
    total = (await db.execute(count_stmt)).scalar() or 0

    # Page
    offset = (page_number - 1) * page_size
    stmt = stmt.order_by(User.created_at.desc()).offset(offset).limit(page_size)

    result = await db.execute(stmt)
    users = list(result.scalars().all())

    return {
        "data": [_user_to_jsonapi(u) for u in users],
        "meta": build_meta(total, page_number, page_size),
    }


@router.get("/users/{email}")
async def show_user(
    email: str,
    user: AuthenticatedUser = Depends(require_admin_or_audit),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Show a single user."""
    result = await db.execute(select(User).where(User.email == email))
    target = result.scalar_one_or_none()
    if target is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    return {"data": _user_to_jsonapi(target)}


class UserUpdateAttributes(BaseModel):
    """Updatable user attributes."""

    model_config = ConfigDict(populate_by_name=True)

    is_active: bool | None = Field(None, alias="is-active")
    display_name: str | None = Field(None, alias="display-name")
    password: str | None = None


class UserUpdateData(BaseModel):
    type: str = "users"
    attributes: UserUpdateAttributes


class UserUpdateRequest(BaseModel):
    data: UserUpdateData


async def _revoke_all_user_access(db: AsyncSession, email: str) -> None:
    """Full offboarding revocation: web sessions, the cached token-role set
    (`tp:token_roles:`, 60s TTL — otherwise a deactivated admin keeps cached
    admin roles on API-token requests), and every API token *bound to* the
    identity (`bound_to == email`). Detached service tokens (`bound_to` NULL)
    are org-level, not this user's, so they are intentionally left alone. Used
    by both deactivate and delete so neither leaves a window. VCS identity links go
    too: each is a standing delegation of the identity on PR comments."""
    from terrapod.api.dependencies import _TOKEN_ROLES_PREFIX
    from terrapod.auth.api_tokens import revoke_all_for_user
    from terrapod.auth.sessions import revoke_all_user_sessions
    from terrapod.redis.client import get_redis_client
    from terrapod.services import vcs_identity_service

    await revoke_all_user_sessions(email)
    await get_redis_client().delete(_TOKEN_ROLES_PREFIX + email)
    await revoke_all_for_user(db, email)
    await vcs_identity_service.delete_all_for_email(db, email)


@router.patch("/users/{email}")
async def update_user(
    email: str,
    body: UserUpdateRequest,
    user: AuthenticatedUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Update a user (admin only). Deactivating revokes all sessions."""
    result = await db.execute(select(User).where(User.email == email))
    target = result.scalar_one_or_none()
    if target is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    attrs = body.data.attributes
    if attrs.display_name is not None:
        target.display_name = attrs.display_name

    if attrs.password is not None:
        try:
            validate_password_strength(attrs.password, [email])
        except ValueError as e:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=str(e),
            ) from None
        target.password_hash = await hash_password(attrs.password)
        # A reset is how an admin takes an account back, so the credentials
        # issued under the old password must stop working (GHSA-pwrq-j4cv-w7qg).
        # Without this the whole point is lost: whoever is already signed in
        # stays signed in, with whatever roles their session carries.
        #
        # Sessions and the cached token-role set only — NOT the user's API
        # tokens. Those are separate credentials the user minted deliberately,
        # and a routine password rotation that silently broke someone's
        # automation would be a worse trap than the one being closed. Offboarding
        # is what revokes everything: see `_revoke_all_user_access`.
        await revoke_all_user_sessions(email)
        await invalidate_token_roles(email)
        logger.info("Reset password for user", target_email=email, by=user.email)

    if attrs.is_active is not None:
        target.is_active = attrs.is_active
        if not attrs.is_active:
            await _revoke_all_user_access(db, email)
            logger.info("Deactivated user and revoked access", target_email=email, by=user.email)

    await db.commit()
    await db.refresh(target)
    return {"data": _user_to_jsonapi(target)}


@router.delete("/users/{email}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_user(
    email: str,
    user: AuthenticatedUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> None:
    """Delete a user (admin only). Cascades: revokes sessions + token-role cache
    + API tokens, deletes role assignments."""
    result = await db.execute(select(User).where(User.email == email))
    target = result.scalar_one_or_none()
    if target is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    await _revoke_all_user_access(db, email)

    # Delete role assignments — through the ORM, one row at a time, NOT as bulk
    # Core DELETEs. Both tables are replicated, and the outbox hook reads
    # `session.deleted`, which a bulk statement never populates. A bulk delete
    # therefore removed the grants here and emitted nothing, so a deleted admin
    # kept `admin` on the standby — and since SSO users have no `users` row at
    # all, the identity would still authenticate and pick the grant back up.
    for assignment_model in (RoleAssignment, PlatformRoleAssignment):
        rows = (
            (await db.execute(select(assignment_model).where(assignment_model.email == email)))
            .scalars()
            .all()
        )
        for row in rows:
            await db.delete(row)

    # Delete user
    await db.delete(target)
    await db.commit()
    logger.info("Deleted user", target_email=email, by=user.email)
