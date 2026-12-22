"""Authentication router.

All authentication — local password, OIDC, SAML — goes through the same
/authorize -> login -> /callback -> /token pipeline. The API server is the
single gateway for all IDP communication.

UX CONTRACT: Auth endpoints are consumed by the web frontend:
  - web/src/app/login/page.tsx (provider list, local login)
  - web/src/app/settings/sessions/page.tsx (session management)
  Changes to response shapes, attribute names, or status codes here MUST be
  matched by corresponding updates to those frontend pages.

Consumers:
    Web UI:
        GET  /api/terrapod/v1/auth/providers         — login page provider list
        POST /api/terrapod/v1/auth/local/authorize   — direct JSON login (no redirect)
        POST /api/terrapod/v1/auth/token             — exchange code for session
        POST /api/terrapod/v1/auth/logout            — revoke current session
        GET  /api/terrapod/v1/auth/sessions          — sessions management page
        GET  /api/terrapod/v1/auth/sessions/all      — admin sessions view
        DELETE /api/terrapod/v1/auth/sessions/user/{email} — admin revoke
"""

import hmac
from datetime import datetime
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from terrapod.api.prefixes import NATIVE_LEGACY_PREFIX, NATIVE_PREFIX
from terrapod.auth.auth_state import (
    AuthCode,
    AuthState,
    consume_auth_code,
    consume_auth_state,
    generate_code,
    generate_state,
    store_auth_code,
    store_auth_state,
)
from terrapod.auth.claims_mapper import claims_rules_for_provider
from terrapod.auth.connectors import get_connector, get_default_connector, list_connectors
from terrapod.auth.pkce import s256_challenge
from terrapod.auth.redirect_uri import InvalidRedirectURI
from terrapod.auth.sessions import (
    create_session,
    get_session,
    get_session_ttl,
    list_all_sessions,
    list_user_sessions,
    revoke_all_user_sessions,
    revoke_session,
)
from terrapod.config import settings
from terrapod.db.session import get_db
from terrapod.logging_config import get_logger
from terrapod.services.sso_service import process_login


def _sso_url_prefix() -> str:
    """Prefix for URLs we hand to the identity provider.

    Not the same question as "which prefix do we serve". These URLs are
    *registered* with the IdP, which validates what we send against its own
    allow-list — so the deprecated alias serving `/api/terrapod/v1/auth/callback`
    does not make it safe to start asserting `/api/v1/auth/callback`. The
    request is refused at the IdP, before it ever reaches us.

    Hence an explicit operator switch rather than a silent follow-on from the
    routing change: register the new URLs with your IdP, then flip
    `auth.legacy_callback_url` to false. See docs/upgrading-to-2.0.md.
    """
    # An explicitly-set `terrapod_prefix` still wins. It used to build these
    # URLs directly, so an operator may have set it to move the callback; going
    # silent on it would be the exact failure the config-channel contract exists
    # to prevent — a knob that looks set and does nothing.
    configured = settings.terrapod_prefix
    if configured and configured not in (NATIVE_PREFIX, NATIVE_LEGACY_PREFIX):
        return configured
    return NATIVE_LEGACY_PREFIX if settings.auth.legacy_callback_url else NATIVE_PREFIX


def _saml_acs_url(connector: object) -> str:
    """This deployment's externally-reachable SAML ACS URL.

    One function for both sides of the flow. The AuthnRequest advertises it and
    the ACS endpoint checks assertions against it, and those two have to be the
    same string: what we advertise is what the IDP mirrors back as `Destination`
    and `Recipient`.

    `acs_url` on the provider wins — it is there for a deployment whose external
    path is not the one it serves internally. Otherwise it is built from
    `auth.callback_base_url`, which is what the operator registered with the IDP,
    and only then from `external_url`. That order matters: checking an assertion
    against a different base than the one we advertised is how a security check
    turns into a login outage.

    The prefix comes from `_sso_url_prefix`, not from `settings.terrapod_prefix`
    directly: on this line both native prefixes are served, but only the one the
    operator registered with the IDP may be *asserted*, and that is a deliberate
    switch rather than a follow-on from the routing change.
    """
    override = getattr(connector, "configured_acs_url", "")
    if override:
        return str(override).rstrip("/")
    base = (settings.auth.callback_base_url or settings.external_url or "").rstrip("/")
    return f"{base}{_sso_url_prefix()}/auth/saml/acs"


def _idp_callback_url(connector: object) -> str:
    """Where the IDP sends the user back.

    SAML posts its assertion to the ACS endpoint; OIDC redirects to the shared
    callback. The SAML branch used to be missing, so the AuthnRequest advertised
    `/auth/callback` — a GET-only route that cannot accept an assertion — while
    the assertion actually arrives at `/auth/saml/acs`.
    """
    if getattr(connector, "provider_type", "") == "saml":
        return _saml_acs_url(connector)
    return f"{settings.auth.callback_base_url}{_sso_url_prefix()}/auth/callback"


router = APIRouter(prefix="/auth", tags=["auth"])
logger = get_logger(__name__)


# --- Pydantic models ---


class ProviderInfo(BaseModel):
    name: str
    type: str
    display_name: str


class ProvidersResponse(BaseModel):
    providers: list[ProviderInfo]
    default_provider: str | None = None


class LocalAuthorizeRequest(BaseModel):
    email: str
    password: str
    code_challenge: str
    code_challenge_method: str = "S256"
    state: str = ""


class LocalAuthorizeResponse(BaseModel):
    code: str
    state: str


class TokenExchangeResponse(BaseModel):
    session_token: str
    expires_at: str
    email: str
    roles: list[str]


class SessionInfo(BaseModel):
    email: str
    roles: list[str]
    provider_name: str
    created_at: str
    expires_at: str
    last_active_at: str
    token_hint: str
    is_current: bool = False


class SessionStatus(BaseModel):
    """Live status of the caller's web session (#726).

    The web session-expiry banner polls this to reconcile against the
    server's TRUE remaining TTL rather than a stale client-cached expiry —
    SSE-driven views slide the server session without emitting the
    ``X-Session-Expires`` header, so the client clock drifts. ``ttl_seconds``
    is the authoritative remaining lifetime read straight off Redis (no
    slide); a 401 from this endpoint is the authoritative "session is gone"
    signal that should trigger a re-login.
    """

    authenticated: bool
    ttl_seconds: int


# --- Endpoints ---


@router.get("/providers", response_model=ProvidersResponse)
async def list_providers() -> ProvidersResponse:
    """List configured auth providers."""
    providers = [ProviderInfo(**p) for p in list_connectors()]
    return ProvidersResponse(
        providers=providers,
        default_provider=settings.auth.sso.default_provider or None,
    )


@router.get("/authorize")
async def authorize(
    redirect_uri: str = Query(..., description="Client callback URL"),
    code_challenge: str = Query(..., description="PKCE S256 code challenge"),
    state: str = Query(..., description="Client-generated state parameter"),
    response_type: str = Query("code"),
    provider: str = Query("", description="Provider name (default if empty)"),
    code_challenge_method: str = Query("S256"),
) -> RedirectResponse:
    """Start the auth flow.

    Stores auth state in Redis, then redirects (302) to the provider's login.
    """
    if response_type != "code":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only response_type=code is supported",
        )

    if code_challenge_method != "S256":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only S256 code_challenge_method is supported",
        )

    # Resolve provider
    if provider:
        connector = get_connector(provider)
    else:
        connector = get_default_connector()

    if connector is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Provider not found: {provider or '(default)'}",
        )

    # Generate IDP-facing state
    idp_state = generate_state()

    # Build callback URL for the IDP
    callback_url = _idp_callback_url(connector)

    # Build authorization request to the provider
    auth_request = await connector.build_authorization_request(
        callback_url=callback_url,
        state=idp_state,
    )

    # Store auth state in Redis
    auth_state = AuthState(
        provider_name=connector.name,
        client_redirect_uri=redirect_uri,
        client_state=state,
        code_challenge=code_challenge,
        code_challenge_method=code_challenge_method,
        idp_state=idp_state,
        nonce=auth_request.nonce,
        idp_code_verifier=auth_request.code_verifier,
        saml_request_id=auth_request.request_id,
    )
    # store_auth_state validates client_redirect_uri. This route 302s the
    # authorization code straight at whatever is stored here, with no
    # intermediate page, so an unvalidated value is a one-click account
    # takeover (#cq5h).
    try:
        await store_auth_state(auth_state)
    except InvalidRedirectURI as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    logger.info(
        "Authorize: redirecting to provider",
        provider=connector.name,
        client_redirect_uri=redirect_uri,
    )

    return RedirectResponse(url=auth_request.authorize_url, status_code=302)


@router.post("/local/authorize", response_model=LocalAuthorizeResponse)
async def local_authorize(
    body: LocalAuthorizeRequest,
    db: AsyncSession = Depends(get_db),
) -> LocalAuthorizeResponse:
    """Authenticate with local credentials + PKCE in a single JSON call.

    Used by the Web UI to avoid the redirect dance.
    """
    if body.code_challenge_method != "S256":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only S256 code_challenge_method is supported",
        )

    connector = get_connector("local")
    if connector is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Local authentication is not enabled",
        )

    try:
        identity = await connector.handle_callback(
            callback_url="",
            db=db,
            email=body.email,
            password=body.password,
        )
    except ValueError as e:
        logger.info("Local login failed", email=body.email, error=str(e))
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=str(e),
        ) from e

    claims_rules = _get_claims_rules("local")
    login = await process_login(db, identity, claims_rules)

    _enforce_external_sso_requirement("local", login.roles)

    code = generate_code()
    auth_code = AuthCode(
        email=login.email,
        roles=login.roles,
        subject=login.subject,
        provider_name="local",
        code_challenge=body.code_challenge,
        code_challenge_method=body.code_challenge_method,
        display_name=login.display_name,
    )
    await store_auth_code(code, auth_code)

    logger.info("Local authorize: issued code", email=login.email)
    return LocalAuthorizeResponse(code=code, state=body.state)


@router.post("/local/login")
async def local_login_submit(
    state: str = Form(...),
    email: str = Form(...),
    password: str = Form(...),
    db: AsyncSession = Depends(get_db),
) -> RedirectResponse:
    """Handle local login form submission."""
    auth_state = await consume_auth_state(state)
    if auth_state is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired auth state",
        )

    if auth_state.provider_name not in ("local", "pending"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Auth state is not for local provider",
        )

    connector = get_connector("local")
    if connector is None:
        # 400, not 500. `auth.local_enabled=false` is a deliberate operator
        # choice, and reporting it as a server error pages somebody about their
        # own configuration -- the one direction a status code must not be wrong
        # in. The sibling `/local/authorize` has always answered 400 for exactly
        # this condition; the two disagreeing is how an operator learns to
        # distrust both. Reachable only if the form was rendered before local
        # auth was turned off, which is precisely the window a 5xx would
        # misattribute.
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Local authentication is not enabled",
        )

    try:
        identity = await connector.handle_callback(
            callback_url="",
            db=db,
            email=email,
            password=password,
        )
    except ValueError as e:
        logger.info("Local login failed", email=email, error=str(e))
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=str(e),
        ) from e

    claims_rules = _get_claims_rules(auth_state.provider_name)
    login = await process_login(db, identity, claims_rules)

    _enforce_external_sso_requirement("local", login.roles)

    code = generate_code()
    auth_code = AuthCode(
        email=login.email,
        roles=login.roles,
        subject=login.subject,
        provider_name="local",
        code_challenge=auth_state.code_challenge,
        code_challenge_method=auth_state.code_challenge_method,
        display_name=login.display_name,
    )
    await store_auth_code(code, auth_code)

    if auth_state.credential_type == "api_token":
        redirect_url = _build_cli_complete_url(
            code, auth_state.client_state, auth_state.client_redirect_uri
        )
    else:
        separator = "&" if "?" in auth_state.client_redirect_uri else "?"
        redirect_url = f"{auth_state.client_redirect_uri}{separator}code={code}&state={auth_state.client_state}"

    logger.info("Local login: redirecting to client", email=login.email)
    return RedirectResponse(url=redirect_url, status_code=302)


@router.get("/cli-sso-redirect")
async def cli_sso_redirect(
    provider: str = Query(...),
    cli_state: str = Query(...),
) -> RedirectResponse:
    """Redirect CLI login to chosen SSO provider.

    The login page redirects here when a user clicks an SSO button during
    a CLI login flow. Consumes the pending auth state, starts the chosen
    IDP flow, and stores new auth state with the selected provider.
    """
    auth_state = await consume_auth_state(cli_state)
    if auth_state is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired auth state",
        )
    if auth_state.credential_type != "api_token":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Not a CLI login flow",
        )

    connector = get_connector(provider)
    if connector is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Provider not found: {provider}",
        )

    idp_state = generate_state()
    callback_url = _idp_callback_url(connector)

    auth_request = await connector.build_authorization_request(
        callback_url=callback_url,
        state=idp_state,
    )

    # New AuthState with chosen provider, carrying over CLI params
    new_state = AuthState(
        provider_name=connector.name,
        client_redirect_uri=auth_state.client_redirect_uri,
        client_state=auth_state.client_state,
        code_challenge=auth_state.code_challenge,
        code_challenge_method=auth_state.code_challenge_method,
        idp_state=idp_state,
        nonce=auth_request.nonce,
        idp_code_verifier=auth_request.code_verifier,
        saml_request_id=auth_request.request_id,
        credential_type="api_token",
    )
    # Re-validated on carry-forward: the credential type changes here, so a
    # same-origin session URI must not be laundered into a CLI state.
    try:
        await store_auth_state(new_state)
    except InvalidRedirectURI as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    logger.info(
        "CLI SSO redirect: redirecting to provider",
        provider=connector.name,
    )

    return RedirectResponse(url=auth_request.authorize_url, status_code=302)


@router.get("/callback")
async def callback(
    code: str = Query(..., description="Authorization code from IDP"),
    state: str = Query(..., description="State parameter from IDP"),
    db: AsyncSession = Depends(get_db),
) -> RedirectResponse:
    """Handle the OIDC IDP callback."""
    auth_state = await consume_auth_state(state)
    if auth_state is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired auth state",
        )

    connector = get_connector(auth_state.provider_name)
    if connector is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Provider {auth_state.provider_name} no longer configured",
        )

    callback_url = f"{settings.auth.callback_base_url}{_sso_url_prefix()}/auth/callback"

    try:
        identity = await connector.handle_callback(
            callback_url=callback_url,
            code=code,
            state=state,
            code_verifier=auth_state.idp_code_verifier,
        )
    except ValueError as e:
        logger.error("SSO callback failed", provider=auth_state.provider_name, error=str(e))
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Authentication failed: {e}",
        ) from e

    claims_rules = _get_claims_rules(auth_state.provider_name)
    login = await process_login(db, identity, claims_rules)

    _enforce_external_sso_requirement(auth_state.provider_name, login.roles)

    max_session_ttl = _compute_max_session_ttl(identity.id_token_expires_at)

    terrapod_code = generate_code()
    auth_code = AuthCode(
        email=login.email,
        roles=login.roles,
        subject=login.subject,
        provider_name=auth_state.provider_name,
        code_challenge=auth_state.code_challenge,
        code_challenge_method=auth_state.code_challenge_method,
        display_name=login.display_name,
        max_session_ttl=max_session_ttl,
        credential_type=auth_state.credential_type,
    )
    await store_auth_code(terrapod_code, auth_code)

    if auth_state.credential_type == "api_token":
        redirect_url = _build_cli_complete_url(
            terrapod_code, auth_state.client_state, auth_state.client_redirect_uri
        )
    else:
        separator = "&" if "?" in auth_state.client_redirect_uri else "?"
        redirect_url = (
            f"{auth_state.client_redirect_uri}{separator}"
            f"code={terrapod_code}&state={auth_state.client_state}"
        )

    logger.info(
        "Callback: redirecting to client",
        provider=auth_state.provider_name,
        email=login.email,
    )

    return RedirectResponse(url=redirect_url, status_code=302)


@router.post("/saml/acs")
async def saml_acs(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> RedirectResponse:
    """SAML Assertion Consumer Service endpoint."""
    form = await request.form()
    saml_response = form.get("SAMLResponse")
    relay_state = form.get("RelayState", "")

    if not saml_response:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing SAMLResponse",
        )

    auth_state = await consume_auth_state(str(relay_state))
    if auth_state is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired auth state",
        )

    connector = get_connector(auth_state.provider_name)
    if connector is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Provider {auth_state.provider_name} no longer configured",
        )

    acs_url = _saml_acs_url(connector)

    try:
        identity = await connector.handle_callback(
            callback_url=acs_url,
            saml_response=str(saml_response),
            relay_state=str(relay_state),
            expected_request_id=auth_state.saml_request_id,
        )
    except ValueError as e:
        logger.error("SAML callback failed", provider=auth_state.provider_name, error=str(e))
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"SAML authentication failed: {e}",
        ) from e

    claims_rules = _get_claims_rules(auth_state.provider_name)
    login = await process_login(db, identity, claims_rules)

    _enforce_external_sso_requirement(auth_state.provider_name, login.roles)

    terrapod_code = generate_code()
    auth_code = AuthCode(
        email=login.email,
        roles=login.roles,
        subject=login.subject,
        provider_name=auth_state.provider_name,
        code_challenge=auth_state.code_challenge,
        code_challenge_method=auth_state.code_challenge_method,
        display_name=login.display_name,
        credential_type=auth_state.credential_type,
    )
    await store_auth_code(terrapod_code, auth_code)

    if auth_state.credential_type == "api_token":
        redirect_url = _build_cli_complete_url(
            terrapod_code, auth_state.client_state, auth_state.client_redirect_uri
        )
    else:
        separator = "&" if "?" in auth_state.client_redirect_uri else "?"
        redirect_url = (
            f"{auth_state.client_redirect_uri}{separator}"
            f"code={terrapod_code}&state={auth_state.client_state}"
        )

    return RedirectResponse(url=redirect_url, status_code=302)


@router.post("/token", response_model=TokenExchangeResponse)
async def exchange_token(
    grant_type: str = Form(...),
    code: str = Form(...),
    code_verifier: str = Form(...),
) -> JSONResponse:
    """Exchange a code + PKCE verifier for a session.

    This is the final step of the web UI auth flow.
    """
    if grant_type != "authorization_code":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only grant_type=authorization_code is supported",
        )

    auth_code = await consume_auth_code(code)
    if auth_code is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired authorization code",
        )

    if not _verify_pkce(code_verifier, auth_code.code_challenge, auth_code.code_challenge_method):
        logger.warning("PKCE verification failed", email=auth_code.email)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="PKCE verification failed",
        )

    session = await create_session(
        email=auth_code.email,
        display_name=auth_code.display_name,
        roles=auth_code.roles,
        provider_name=auth_code.provider_name,
        max_ttl=auth_code.max_session_ttl,
        subject=auth_code.subject,
    )

    logger.info(
        "Session created via auth flow",
        email=auth_code.email,
        provider=auth_code.provider_name,
    )

    body = TokenExchangeResponse(
        session_token=session.token,
        expires_at=session.expires_at,
        email=auth_code.email,
        roles=auth_code.roles,
    )
    return JSONResponse(content=body.model_dump(mode="json"))


# --- Session management endpoints ---


@router.get("/session", response_model=SessionStatus)
async def session_status_endpoint(request: Request) -> SessionStatus:
    """Return the caller's live session TTL for the expiry banner (#726).

    Reads the true Redis TTL WITHOUT sliding the session, so the web client
    can reconcile a stale local expiry against the server's real remaining
    lifetime. A 401 (raised by ``_require_session``) means the session is
    genuinely gone — that is the authoritative re-login signal, not a local
    countdown. On the (shouldn't-happen) edge of a live session with no TTL,
    fall back to the full configured lifetime rather than 0 so a transient
    read never triggers a spurious logout; a genuinely-expired session
    surfaces as the 401 above.
    """
    session = await _require_session(request)
    ttl = await get_session_ttl(session.token)
    if ttl is None:
        ttl = settings.auth.session_ttl_hours * 3600
    return SessionStatus(authenticated=True, ttl_seconds=ttl)


@router.get("/sessions", response_model=list[SessionInfo])
async def list_sessions_endpoint(
    request: Request,
) -> list[SessionInfo]:
    """List active sessions for the current user."""
    session = await _require_session(request)
    sessions = await list_user_sessions(session.email)
    return [
        SessionInfo(
            email=s.email,
            roles=s.roles,
            provider_name=s.provider_name,
            created_at=s.created_at,
            expires_at=s.expires_at,
            last_active_at=s.last_active_at,
            token_hint=s.token[-8:],
            is_current=(s.token == session.token),
        )
        for s in sessions
    ]


@router.get("/sessions/all", response_model=list[SessionInfo])
async def list_all_sessions_endpoint(
    request: Request,
) -> list[SessionInfo]:
    """List all active sessions across the platform (admin only)."""
    session = await _require_session(request)
    if "admin" not in session.roles:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin access required",
        )

    sessions = await list_all_sessions()
    return [
        SessionInfo(
            email=s.email,
            roles=s.roles,
            provider_name=s.provider_name,
            created_at=s.created_at,
            expires_at=s.expires_at,
            last_active_at=s.last_active_at,
            token_hint=s.token[-8:],
            is_current=(s.token == session.token),
        )
        for s in sessions
    ]


@router.delete("/sessions/user/{email}")
async def revoke_user_sessions(
    email: str,
    request: Request,
) -> dict[str, int]:
    """Revoke all sessions for a specific user (admin only)."""
    session = await _require_session(request)
    if "admin" not in session.roles:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin access required",
        )

    count = await revoke_all_user_sessions(email)
    logger.info("Admin revoked user sessions", admin=session.email, target=email, count=count)
    return {"revoked": count}


@router.post("/logout")
async def logout(request: Request) -> JSONResponse:
    """Revoke the current session."""
    session = await _require_session(request)
    await revoke_session(session.token)
    logger.info("Session revoked via logout", email=session.email)
    return JSONResponse(content={"status": "logged_out"})


@router.post("/logout/all")
async def logout_all(request: Request) -> JSONResponse:
    """Revoke all sessions for the current user."""
    session = await _require_session(request)
    count = await revoke_all_user_sessions(session.email)
    logger.info("All sessions revoked", email=session.email, count=count)
    return JSONResponse(content={"revoked": count})


# --- Helpers ---


def _build_cli_complete_url(code: str, state: str, redirect_uri: str) -> str:
    """Build redirect URL to the CLI completion page."""
    return (
        f"/auth/cli-complete?code={code}&state={state}&redirect_uri={quote(redirect_uri, safe='')}"
    )


async def _require_session(request: Request):  # type: ignore[no-untyped-def]
    """Extract and validate the session token from the Authorization header."""
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or invalid Authorization header",
            headers={"WWW-Authenticate": "Bearer"},
        )

    token = auth_header[7:]
    session = await get_session(token)
    if session is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired session",
            headers={"WWW-Authenticate": "Bearer"},
        )

    return session


def _verify_pkce(code_verifier: str, code_challenge: str, method: str) -> bool:
    """Verify PKCE code_verifier against stored code_challenge."""
    if method != "S256":
        return False

    computed_challenge = s256_challenge(code_verifier)
    # Timing-safe — the PKCE challenge is attacker-influenced in the token
    # exchange; match every other secret comparison in the codebase.
    return hmac.compare_digest(computed_challenge, code_challenge)


def _enforce_external_sso_requirement(provider_name: str, roles: list[str]) -> None:
    """Enforce require_external_sso_for_roles policy."""
    restricted_roles = settings.auth.require_external_sso_for_roles
    if not restricted_roles or provider_name != "local":
        return

    violations = [r for r in roles if r in restricted_roles]
    if violations:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                f"Roles {violations} require external SSO login. "
                "Local authentication is not permitted for these roles."
            ),
        )


def _compute_max_session_ttl(id_token_expires_at: datetime | None) -> int | None:
    """Compute max session TTL from id_token expiry."""
    if id_token_expires_at is None:
        return None

    from terrapod.db.models import now_utc

    remaining = (id_token_expires_at - now_utc()).total_seconds()
    configured = settings.auth.session_ttl_hours * 3600

    if 0 < remaining < configured:
        return int(remaining)
    return None


def _get_claims_rules(provider_name: str) -> list:
    """Get claims_to_roles rules for a provider from config.

    A thin wrapper over the shared lookup, which distinguishes an unconfigured
    provider (`None`) from a configured one with no rules (`[]`). The login path
    does not need the distinction -- either way it maps no claims -- but the
    token path's revocation check does, so the lookup itself lives in
    `auth/claims_mapper.py` and this collapses the two for callers here.
    """
    return claims_rules_for_provider(provider_name) or []
