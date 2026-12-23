"""Terrapod-native API token CRUD + service-token management (#495).

JSON:API-shaped token management. Terrapod-native surface — mounted ONLY
under /api/terrapod/v1/ (the CLI mints tokens via the /oauth flow, never
here). Do NOT move any of this to /api/v2/ or tfe_v2.py.

UX CONTRACT: consumed by the web frontend
  - web/src/app/settings/tokens/page.tsx
Changes to response shapes, attribute names, or status codes here MUST be
matched by corresponding updates to that page.

Endpoints:
    POST   /users/:user_id/authentication-tokens                  — create token
    GET    /users/:user_id/authentication-tokens                  — list user tokens
    GET    /admin/authentication-tokens                           — list all (admin) [?kind=]
    POST   /admin/authentication-tokens/actions/revoke-all        — revoke all for a user (admin)
    GET    /authentication-tokens/expiring                        — caller-scoped expiring service tokens
    GET    /authentication-tokens/:id                             — show token (value null)
    PATCH  /authentication-tokens/:id                             — re-tag kind (interactive<->service_bound)
    POST   /authentication-tokens/:id/actions/rotate              — rotate secret + reset expiry
    DELETE /authentication-tokens/:id                             — revoke token
"""

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from terrapod.api import serialization
from terrapod.api.dependencies import AuthenticatedUser, effective_platform_roles, get_current_user
from terrapod.api.pagination import paginate
from terrapod.auth.api_tokens import (
    create_api_token,
    get_token_by_id,
    list_all_tokens,
    list_expiring_service_tokens,
    list_user_tokens,
    revoke_all_for_user,
    revoke_token,
    rotate_token,
    token_expires_at,
)
from terrapod.auth.recent_users import user_seen_within_window
from terrapod.config import settings
from terrapod.db.models import User
from terrapod.db.session import get_db
from terrapod.logging_config import get_logger
from terrapod.redis.client import get_redis_client
from terrapod.services.vcs_identity_service import delete_all_for_email

router = APIRouter(tags=["tokens"])
logger = get_logger(__name__)

# Valid token kinds. "interactive" and "service_bound" may be created / re-tagged
# by anyone bound to themselves; "service_detached" is admin-only and handled
# separately (unbound, admin-pinned absolute scope) — gated inline at create/retag.
_ALL_KINDS = {"interactive", "service_bound", "service_detached"}
_TOKEN_ROLES_PREFIX = "tp:token_roles:"


def _rfc3339(dt) -> str:
    # One producer for the FORMAT (#2715): `serialization.rfc3339_or_empty` is the
    # canonical RFC3339-with-Z serializer. This module keeps its own
    # absent-value convention, because that is its wire contract.
    return serialization.rfc3339_or_empty(dt)


class CreateTokenRequest(BaseModel):
    """JSON:API request for creating an authentication token."""

    class Data(BaseModel):
        class Attributes(BaseModel):
            description: str = ""
            lifespan_hours: int | None = None
            kind: str = "interactive"
            pinned_roles: list[str] | None = None

        type: str = "authentication-tokens"
        attributes: Attributes = Attributes()

    data: Data = Data()


class PatchTokenRequest(BaseModel):
    """JSON:API request for re-tagging a token's kind (and pinned roles on convert)."""

    class Data(BaseModel):
        class Attributes(BaseModel):
            kind: str
            pinned_roles: list[str] | None = None

        type: str = "authentication-tokens"
        attributes: Attributes

    data: Data


class RevokeAllRequest(BaseModel):
    email: str


def _token_to_jsonapi(token, raw_value: str | None = None) -> dict:  # type: ignore[no-untyped-def]
    """Convert an APIToken model to JSON:API format."""
    attributes: dict = {
        "description": token.description,
        "kind": token.kind,
        "bound-to": token.bound_to,
        "created-by": token.created_by,
        # The token's pinned scope (service tokens). Null for interactive
        # tokens. The tokens UI surfaces this so an operator can see exactly
        # what a service token is scoped to.
        "pinned-roles": token.pinned_roles,
        # token-type retained for response back-compat (superseded by kind).
        "token-type": token.token_type,
        "created-at": _rfc3339(token.created_at),
        "rotated-at": _rfc3339(token.rotated_at),
        "last-used-at": _rfc3339(token.last_used_at),
        "expires-at": _rfc3339(token_expires_at(token)),
        "lifespan-hours": token.lifespan_hours,
        # The raw token value is only included at creation/rotation time.
        "token": raw_value,
    }
    return {
        "id": token.id,
        "type": "authentication-tokens",
        "attributes": attributes,
    }


def _is_admin(user: AuthenticatedUser) -> bool:
    return "admin" in effective_platform_roles(user)


def _username(user: AuthenticatedUser) -> str:
    return user.email.split("@")[0] if user.email else ""


async def _resolve_subject_email(db: AsyncSession, user_id: str) -> str:
    """The email a delegated token should be bound to, or 403/404.

    `bound_to` is an EMAIL -- `dependencies.py` resolves a token's roles with
    `_resolve_user_roles(db, api_token.bound_to)`, and `_bound_token_owner_active`
    matches it against `User.email`. The path segment is not: `_username()`
    compares it against the local part, so `/users/planner/...` carries a
    username. Binding the raw path value would store a username where an email
    is expected.

    That is not merely untidy. An unknown `bound_to` resolves to NO roles, and
    for an SSO identity a missing `users` row is deliberately not a rejection
    (#495) -- so a typo would mint a live token bound to nobody, whose
    behaviour depends on whichever check notices first. Refuse instead.

    A full email is required here, because a bare username cannot be turned
    into one for an SSO identity that has no local row, and guessing a domain
    is exactly how you mint a token for the wrong person.
    """
    if "@" not in user_id:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                "Creating a token for another user requires their full email "
                "address in the path, not a username: the token is bound by "
                "email and a username cannot be resolved to one for an "
                "identity with no local account."
            ),
        )

    # A local account is proof enough on its own.
    row = (await db.execute(select(User).where(User.email == user_id))).scalar_one_or_none()
    if row is not None:
        if not row.is_active:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"User {user_id} is deactivated; a token for them would not authenticate.",
            )
        return user_id

    # No local row: an SSO identity the deployment has actually seen is fine,
    # anything else is a guess. This is the same evidence `bound_token_idle_days`
    # already uses to decide a bound token's owner is still real.
    if await user_seen_within_window(user_id):
        return user_id

    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail=(
            f"No known user {user_id}. A token can only be delegated to an "
            "identity with a local account or one that has signed in recently "
            "-- otherwise it would be bound to nobody and carry no roles."
        ),
    )


def _reject_scope_escape(user: AuthenticatedUser, new_kind: str, pinned: list[str] | None) -> None:
    """A scoped token may not mint or re-tag a credential wider than itself.

    `service_bound` carries the intersection of its pinned roles and its
    owner's live roles; `service_detached` carries its pin absolutely. Either
    way the pin is the whole point of the kind, and three token endpoints could
    step around it without needing any role the caller does not already hold:
    creating an `interactive` token for the same owner yields that owner's
    FULL live roles, and re-tagging the scoped token itself to `interactive`
    nulls `pinned_roles` outright. No permission check catches that, because
    the escalation is not from one role to another — it is from the
    *credential's* scope back up to the *person's*.

    Three callers are deliberately unaffected. A **session** is a person acting
    as themselves, which is the thing a pin is measured against. An
    **interactive token** already carries its owner's live roles, so it widens
    nothing. And an **effectively-admin** caller already holds the maximum
    scope, so there is nothing above it to escape to — without that case a
    detached admin token could not pin a NARROWER role, which is the normal
    administrative act this guard must not block.
    """
    # Keyed on the kind, not the auth method: a linked VCS identity is scoped too.
    if user.kind == "interactive":
        return

    own = effective_platform_roles(user)
    if "admin" in own:
        return

    if new_kind == "interactive":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "A scoped service token cannot create or convert a token to "
                "'interactive'. That token would carry its owner's full live roles, "
                "escaping the pin this credential was issued with. Manage tokens "
                "from an interactive session or token instead."
            ),
        )

    extra = sorted(set(pinned or []) - own)
    if extra:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "A scoped service token cannot pin roles outside its own scope: " + ", ".join(extra)
            ),
        )


@router.post("/users/{user_id}/authentication-tokens")
async def create_user_token(
    user_id: str,
    body: CreateTokenRequest,
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Create an authentication token for a user.

    The user_id in the path must match the authenticated user (or admin).
    Anyone may create `interactive` or `service_bound` tokens (bound to
    themselves). `service_detached` is admin-only and unbound — the admin
    pins its absolute scope.
    """
    is_self = user_id == _username(user) or user_id == user.email
    if not is_self and not _is_admin(user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cannot create tokens for other users",
        )

    # The path segment decides who the token is FOR (#1838). It used to gate
    # authorization and then be discarded, so an admin posting to another
    # user's endpoint received an ordinary admin token while the path, the
    # response and the audit trail all said otherwise. Every "this role must be
    # denied" test written against it passed while exercising admin rights.
    subject_email = user.email if is_self else await _resolve_subject_email(db, user_id)

    kind = body.data.attributes.kind
    if kind not in _ALL_KINDS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Invalid token kind: {kind}",
        )

    _reject_scope_escape(user, kind, body.data.attributes.pinned_roles)

    if kind == "service_detached":
        # Detached tokens are admin-only and unbound (no owner); the admin
        # pins the absolute scope. Effective-admin is kind-attenuated.
        if "admin" not in effective_platform_roles(user):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Detached service tokens are admin-only",
            )
        bound_to = None
        pinned = body.data.attributes.pinned_roles or []
    elif kind == "service_bound":
        bound_to = subject_email
        pinned = body.data.attributes.pinned_roles
    else:  # interactive
        bound_to = subject_email
        pinned = None

    # The provider of the OWNING identity, not the minter's. Minting for yourself
    # carries your own; a delegated mint resolved the subject out of the `users`
    # table, which holds local accounts only (an SSO identity deliberately has no
    # row there -- see _resolve_subject_email), so that owner is local. A detached
    # token owns no identity and gets None.
    owner_provider = user.identity_provider if is_self else (None if bound_to is None else "local")
    # Only a self-mint knows the owner's subject. A delegated mint resolves a local
    # account by email and has no `sub` to record, so the token matches unpinned
    # assignments only -- which is the fail-closed direction, and correct: an admin
    # minting for someone else should not be able to claim that person's subject.
    owner_subject = user.identity_subject if is_self else None
    api_token, raw_token = await create_api_token(
        db=db,
        bound_to=bound_to,
        created_by=user.email,
        identity_provider=owner_provider,
        identity_subject=owner_subject,
        kind=kind,
        description=body.data.attributes.description,
        lifespan_hours=body.data.attributes.lifespan_hours,
        pinned_roles=pinned,
    )

    return JSONResponse(
        status_code=status.HTTP_201_CREATED,
        content={"data": _token_to_jsonapi(api_token, raw_value=raw_token)},
    )


@router.get("/users/{user_id}/authentication-tokens")
async def list_user_tokens_endpoint(
    user_id: str,
    request: Request = None,
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """List the named user's tokens (never includes detached tokens).

    The path segment names WHOSE tokens these are, exactly as it does on the
    create endpoint (#1838). It used to gate authorization and then be
    discarded, so an admin listing `/users/alice@example.com/…` got **their
    own** tokens back under Alice's path — verbatim the defect #1838 fixed one
    endpoint along, and the same mistake of treating `user_id` as a permission
    check rather than as the subject.

    It matters more now than it did: #1838 made it possible to CREATE a token
    bound to another user, and this is the endpoint for finding them again.
    Returning the caller's own tokens instead makes a delegated token look as
    though it does not exist.
    """
    is_self = user_id == _username(user) or user_id == user.email
    if not is_self and not _is_admin(user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cannot list tokens for other users",
        )

    # Accept the same identifiers create does, so a caller can list back what
    # it just made using the identifier it used to make it.
    subject_email = user.email if is_self else await _resolve_subject_email(db, user_id)

    tokens = await list_user_tokens(db, subject_email)
    items = [_token_to_jsonapi(t) for t in tokens]
    page_items, meta = paginate(items, request)
    return JSONResponse(content={"data": page_items, "meta": meta})


@router.get("/admin/authentication-tokens")
async def list_all_tokens_endpoint(
    kind: str | None = Query(default=None),
    request: Request = None,
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """List all authentication tokens across all users (admin only).

    Optional ``?kind=`` filter. A valid-but-unpopulated kind (e.g.
    service_detached before it exists) returns an empty set, not an error.
    """
    if not _is_admin(user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin access required",
        )
    if kind is not None and kind not in _ALL_KINDS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Invalid token kind: {kind}",
        )

    tokens = await list_all_tokens(db, kind=kind)
    items = [_token_to_jsonapi(t) for t in tokens]
    page_items, meta = paginate(items, request)
    return JSONResponse(content={"data": page_items, "meta": meta})


@router.post("/admin/authentication-tokens/actions/revoke-all")
async def revoke_all_tokens_for_user(
    body: RevokeAllRequest,
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Revoke every token bound to an identity — urgent offboarding (admin only)."""
    if not _is_admin(user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin access required",
        )

    count = await revoke_all_for_user(db, body.email)
    await delete_all_for_email(db, body.email)
    await db.commit()
    # Bust the cached role resolution for the now-token-less identity.
    await get_redis_client().delete(f"{_TOKEN_ROLES_PREFIX}{body.email}")

    return JSONResponse(content={"data": {"email": body.email, "revoked": count}})


@router.get("/authentication-tokens/expiring")
async def list_expiring_tokens(
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Service tokens nearing expiry, scoped to the caller (#495).

    Own ``service_bound`` for everyone; plus all ``service_detached`` for
    admins. Drives the in-app nav-bar/login warnings.
    """
    tokens = await list_expiring_service_tokens(
        db,
        caller_email=user.email,
        is_admin=_is_admin(user),
        within_days=settings.auth.token_expiry_warning_days,
    )
    return JSONResponse(content={"data": [_token_to_jsonapi(t) for t in tokens]})


@router.get("/authentication-tokens/{token_id}")
async def show_token(
    token_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Show an authentication token (value is null — only available at creation)."""
    api_token = await get_token_by_id(db, token_id)
    if api_token is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Token not found")

    if api_token.bound_to != user.email and not _is_admin(user):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied")

    return JSONResponse(content={"data": _token_to_jsonapi(api_token)})


@router.patch("/authentication-tokens/{token_id}")
async def retag_token(
    token_id: str,
    body: PatchTokenRequest,
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Re-tag a token's kind.

    interactive <-> service_bound is owner-or-admin. Converting to/from
    service_detached is admin-only: TO detached unbinds the token and pins
    the supplied absolute scope; FROM detached binds it to the acting admin.
    """
    api_token = await get_token_by_id(db, token_id)
    if api_token is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Token not found")

    if api_token.bound_to != user.email and not _is_admin(user):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied")

    new_kind = body.data.attributes.kind
    if new_kind not in _ALL_KINDS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Invalid token kind: {new_kind}",
        )

    _reject_scope_escape(user, new_kind, body.data.attributes.pinned_roles)

    if (new_kind == "service_detached" or api_token.kind == "service_detached") and (
        "admin" not in effective_platform_roles(user)
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Converting to/from detached is admin-only",
        )

    affected = {api_token.bound_to}
    if new_kind == "service_detached":
        api_token.kind = "service_detached"
        api_token.bound_to = None
        api_token.pinned_roles = body.data.attributes.pinned_roles or []
    else:
        api_token.kind = new_kind
        if api_token.bound_to is None:  # coming from detached → bind to the acting admin
            api_token.bound_to = user.email
        if new_kind == "interactive":
            api_token.pinned_roles = None
        elif body.data.attributes.pinned_roles is not None:
            api_token.pinned_roles = body.data.attributes.pinned_roles
    affected.add(api_token.bound_to)

    await db.commit()
    await db.refresh(api_token)
    # Bust cached role resolution for any affected identity (#495 B3).
    redis = get_redis_client()
    for email in affected:
        if email:
            await redis.delete(f"{_TOKEN_ROLES_PREFIX}{email}")
    return JSONResponse(content={"data": _token_to_jsonapi(api_token)})


@router.post("/authentication-tokens/{token_id}/actions/rotate")
async def rotate_token_endpoint(
    token_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Rotate a token's secret + reset its expiry clock (owner or admin)."""
    api_token = await get_token_by_id(db, token_id)
    if api_token is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Token not found")

    if api_token.bound_to != user.email and not _is_admin(user):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied")

    # Ownership is not enough, and GHSA-f7rp-jm3g-3q6p is why: a scoped token
    # authenticates as its OWNER, so "it is your token" is satisfied by every
    # token that owner holds -- including the `interactive` one that carries
    # their full live roles. Rotate returns the new secret in the response, so
    # without this a `service_bound` token pinned to one narrow role could
    # rotate its owner's interactive token and read out a credential with the
    # owner's whole scope. That advisory's own remediation asked for the
    # restriction on "token create, retag and rotate"; it reached the first two.
    #
    # Judged against the STORED token, because that is the credential whose
    # secret is about to be reissued. A scoped token rotating ITSELF passes:
    # same kind, same pin, and rotate changes neither -- only the secret. The
    # one refusal that is not an escalation is a self-rotate whose pin has
    # drifted ABOVE the owner's live roles, which fails closed and is pinned by
    # a test rather than left to be discovered.
    _reject_scope_escape(user, api_token.kind, api_token.pinned_roles)

    rotated = await rotate_token(db, token_id)
    assert rotated is not None  # just fetched it above
    token, raw_token = rotated
    await db.commit()

    return JSONResponse(content={"data": _token_to_jsonapi(token, raw_value=raw_token)})


@router.delete("/authentication-tokens/{token_id}")
async def delete_token(
    token_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Revoke (delete) an authentication token (owner or admin)."""
    api_token = await get_token_by_id(db, token_id)
    if api_token is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Token not found")

    if api_token.bound_to != user.email and not _is_admin(user):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied")

    await revoke_token(db, token_id)

    return JSONResponse(status_code=status.HTTP_204_NO_CONTENT, content=None)
