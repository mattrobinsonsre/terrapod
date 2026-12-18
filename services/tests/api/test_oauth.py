"""Tests for OAuth2 terraform login flow.

Tests the service discovery, /oauth/authorize, /oauth/token endpoints
and PKCE verification.
"""

import base64
import hashlib
from unittest.mock import AsyncMock, MagicMock, patch

from httpx import ASGITransport, AsyncClient

from terrapod.api.app import create_application as create_app
from terrapod.api.routers.oauth import _verify_pkce
from terrapod.db.session import get_db


class TestVerifyPKCE:
    def test_valid_s256_challenge(self):
        code_verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
        digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
        code_challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")

        assert _verify_pkce(code_verifier, code_challenge, "S256") is True

    def test_invalid_verifier(self):
        code_verifier = "correct-verifier"
        digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
        code_challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")

        assert _verify_pkce("wrong-verifier", code_challenge, "S256") is False

    def test_unsupported_method(self):
        assert _verify_pkce("verifier", "challenge", "plain") is False


class TestTerraformServiceDiscovery:
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_well_known_terraform_json(
        self, mock_init_db, mock_init_redis, mock_init_storage
    ):
        app = create_app()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/.well-known/terraform.json")

        assert response.status_code == 200
        data = response.json()
        assert "login.v1" in data
        assert data["login.v1"]["grant_types"] == ["authz_code"]
        assert data["login.v1"]["authz"] == "/oauth/authorize"
        assert data["login.v1"]["token"] == "/oauth/token"
        assert data["login.v1"]["ports"] == [10000, 10010]
        assert data["tfe.v2"] == "/api/tfe/v2/"
        assert data["tfe.v2.1"] == "/api/tfe/v2/"
        assert data["tfe.v2.2"] == "/api/tfe/v2/"
        # #550: the running version is advertised so go-terrapod/provider can
        # run a compatibility check (Client.VersionCheck) at startup.
        assert "terrapod-version" in data
        assert isinstance(data["terrapod-version"], str) and data["terrapod-version"]


class TestSessionStatus:
    """#726: GET /auth/session returns the true remaining TTL for the banner."""

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.auth.get_session_ttl", new_callable=AsyncMock)
    @patch("terrapod.api.routers.auth.get_session", new_callable=AsyncMock)
    async def test_returns_ttl_for_valid_session(
        self, mock_get_session, mock_get_ttl, mock_init_db, mock_init_redis, mock_init_storage
    ):
        from terrapod.auth.sessions import Session

        mock_get_session.return_value = Session(
            token="sess-tok",
            email="u@example.com",
            display_name="U",
            roles=["everyone"],
            provider_name="local",
            created_at="2026-01-01T00:00:00+00:00",
            expires_at="2026-01-01T12:00:00+00:00",
            last_active_at="2026-01-01T00:00:00+00:00",
        )
        mock_get_ttl.return_value = 41234

        app = create_app()
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            res = await client.get(
                "/api/terrapod/v1/auth/session",
                headers={"Authorization": "Bearer sess-tok"},
            )

        assert res.status_code == 200
        body = res.json()
        assert body["authenticated"] is True
        assert body["ttl_seconds"] == 41234
        # The endpoint must not slide — it reads the TTL, nothing else.
        mock_get_ttl.assert_awaited_once_with("sess-tok")

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.auth.get_session", new_callable=AsyncMock)
    async def test_no_session_is_401(
        self, mock_get_session, mock_init_db, mock_init_redis, mock_init_storage
    ):
        # A gone/invalid session → 401. This is the authoritative "log back in"
        # signal the banner acts on (never a stale local countdown).
        mock_get_session.return_value = None

        app = create_app()
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            res = await client.get(
                "/api/terrapod/v1/auth/session",
                headers={"Authorization": "Bearer gone"},
            )

        assert res.status_code == 401

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_missing_bearer_is_401(self, mock_init_db, mock_init_redis, mock_init_storage):
        app = create_app()
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            res = await client.get("/api/terrapod/v1/auth/session")

        assert res.status_code == 401


class TestOAuthAuthorize:
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.oauth.store_auth_state")
    async def test_authorize_redirects_to_login_page(
        self,
        mock_store_state,
        mock_init_db,
        mock_init_redis,
        mock_init_storage,
    ):
        app = create_app()
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            follow_redirects=False,
        ) as client:
            response = await client.get(
                "/oauth/authorize",
                params={
                    "client_id": "terraform-cli",
                    "redirect_uri": "http://localhost:10000/login",
                    "state": "client-state",
                    "code_challenge": "challenge123",
                    "code_challenge_method": "S256",
                },
            )

        assert response.status_code == 302
        location = response.headers["location"]
        assert location.startswith("/login?cli_state=")
        mock_store_state.assert_called_once()

        # Verify stored state has credential_type="api_token" and provider="pending"
        stored_state = mock_store_state.call_args[0][0]
        assert stored_state.credential_type == "api_token"
        assert stored_state.provider_name == "pending"
        assert stored_state.code_challenge == "challenge123"

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_authorize_rejects_non_code_response_type(
        self,
        mock_init_db,
        mock_init_redis,
        mock_init_storage,
    ):
        app = create_app()
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(
                "/oauth/authorize",
                params={
                    "response_type": "token",
                    "client_id": "terraform-cli",
                    "redirect_uri": "http://localhost:10000/login",
                    "code_challenge": "challenge123",
                    "code_challenge_method": "S256",
                },
            )

        assert response.status_code == 400


class TestOAuthToken:
    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.oauth.get_redis_client")
    @patch("terrapod.api.routers.oauth.create_api_token")
    @patch("terrapod.api.routers.oauth.consume_auth_code")
    async def test_token_exchange_creates_api_token(
        self,
        mock_consume_code,
        mock_create_token,
        mock_get_redis,
        mock_init_db,
        mock_init_redis,
        mock_init_storage,
    ):
        # Set up PKCE
        code_verifier = "test-code-verifier-that-is-long-enough"
        digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
        code_challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")

        mock_consume_code.return_value = MagicMock(
            email="test@example.com",
            roles=["admin"],
            sso_roles=["admin"],
            provider_name="oidc",
            code_challenge=code_challenge,
            code_challenge_method="S256",
        )

        mock_token = MagicMock(id="at-test123")
        mock_create_token.return_value = (mock_token, "raw-token.tpod.secret")

        mock_redis = AsyncMock()
        mock_get_redis.return_value = mock_redis

        # Mock db dependency
        app = create_app()

        mock_db = AsyncMock()

        async def override_get_db():
            return mock_db

        app.dependency_overrides[get_db] = override_get_db

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/oauth/token",
                data={
                    "grant_type": "authorization_code",
                    "code": "test-code",
                    "code_verifier": code_verifier,
                    "client_id": "terraform-cli",
                    "redirect_uri": "http://localhost:10000/login",
                },
            )

        assert response.status_code == 200
        data = response.json()
        assert data["access_token"] == "raw-token.tpod.secret"
        assert data["token_type"] == "bearer"
        # terraform login mints a SHORT-LIVED token, not a max-lifetime one:
        # the lifespan comes from auth.login_token_ttl_hours (default 12h).
        assert mock_create_token.call_args.kwargs["kind"] == "interactive"
        assert mock_create_token.call_args.kwargs["lifespan_hours"] == 12
        assert mock_create_token.call_args.kwargs["sso_roles"] == ["admin"]

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.oauth.consume_auth_code", new_callable=AsyncMock)
    async def test_token_exchange_rejects_invalid_code(
        self,
        mock_consume_code,
        mock_init_db,
        mock_init_redis,
        mock_init_storage,
    ):
        mock_consume_code.return_value = None

        app = create_app()

        async def override_get_db():
            return AsyncMock()

        app.dependency_overrides[get_db] = override_get_db

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/oauth/token",
                data={
                    "grant_type": "authorization_code",
                    "code": "invalid-code",
                    "code_verifier": "verifier",
                },
            )

        assert response.status_code == 401

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    @patch("terrapod.api.routers.oauth.consume_auth_code", new_callable=AsyncMock)
    async def test_token_exchange_rejects_bad_pkce(
        self,
        mock_consume_code,
        mock_init_db,
        mock_init_redis,
        mock_init_storage,
    ):
        mock_consume_code.return_value = MagicMock(
            email="test@example.com",
            roles=[],
            provider_name="oidc",
            code_challenge="stored-challenge",
            code_challenge_method="S256",
        )

        app = create_app()

        async def override_get_db():
            return AsyncMock()

        app.dependency_overrides[get_db] = override_get_db

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/oauth/token",
                data={
                    "grant_type": "authorization_code",
                    "code": "test-code",
                    "code_verifier": "wrong-verifier",
                },
            )

        assert response.status_code == 401
        assert "PKCE" in response.json()["detail"]

    @patch("terrapod.api.app.init_storage", new_callable=AsyncMock)
    @patch("terrapod.api.app.init_redis")
    @patch("terrapod.api.app.init_db")
    async def test_token_exchange_rejects_wrong_grant_type(
        self, mock_init_db, mock_init_redis, mock_init_storage
    ):
        app = create_app()

        async def override_get_db():
            return AsyncMock()

        app.dependency_overrides[get_db] = override_get_db

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/oauth/token",
                data={
                    "grant_type": "client_credentials",
                    "code": "test-code",
                    "code_verifier": "verifier",
                },
            )

        assert response.status_code == 400
