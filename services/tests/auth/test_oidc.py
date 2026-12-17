"""Tests for the upstream OIDC connector PKCE flow."""

import base64
import hashlib
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlparse

import pytest

from terrapod.auth.connectors.oidc import OIDCConnector, _generate_pkce_pair
from terrapod.config import OIDCProviderConfig


class _FakeJwtClaims(dict):
    def validate(self, leeway: int = 30) -> None:
        pass


class TestGeneratePkcePair:
    def test_challenge_matches_verifier_s256(self):
        verifier, challenge = _generate_pkce_pair()
        digest = hashlib.sha256(verifier.encode("ascii")).digest()
        expected = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
        assert challenge == expected

    def test_verifier_is_unique(self):
        v1, _ = _generate_pkce_pair()
        v2, _ = _generate_pkce_pair()
        assert v1 != v2


class TestOIDCConnectorPkce:
    @pytest.fixture
    def connector(self) -> OIDCConnector:
        config = OIDCProviderConfig(
            name="test-idp",
            issuer_url="https://idp.example.com",
            client_id="client-123",
            client_secret="secret",
            scopes=["openid", "profile"],
        )
        return OIDCConnector(config)

    @patch.object(OIDCConnector, "_ensure_discovery", new_callable=AsyncMock)
    async def test_build_authorization_request_includes_pkce(
        self, mock_discovery: AsyncMock, connector: OIDCConnector
    ):
        mock_discovery.return_value = {
            "authorization_endpoint": "https://idp.example.com/oauth2/authorize",
        }

        req = await connector.build_authorization_request(
            callback_url="https://terrapod.example.com/api/terrapod/v1/auth/callback",
            state="idp-state-xyz",
        )

        assert req.code_verifier is not None
        parsed = urlparse(req.authorize_url)
        params = parse_qs(parsed.query)
        assert params["code_challenge_method"] == ["S256"]
        assert params["code_challenge"] == [
            base64.urlsafe_b64encode(hashlib.sha256(req.code_verifier.encode("ascii")).digest())
            .rstrip(b"=")
            .decode("ascii")
        ]

    @patch("terrapod.auth.connectors.oidc.httpx.AsyncClient")
    @patch.object(OIDCConnector, "_ensure_jwks", new_callable=AsyncMock)
    @patch.object(OIDCConnector, "_ensure_discovery", new_callable=AsyncMock)
    async def test_handle_callback_posts_code_verifier(
        self,
        mock_discovery: AsyncMock,
        mock_jwks: AsyncMock,
        mock_client_cls,
        connector: OIDCConnector,
    ):
        mock_discovery.return_value = {
            "issuer": "https://idp.example.com",
            "token_endpoint": "https://idp.example.com/oauth2/token",
            "userinfo_endpoint": "https://idp.example.com/userinfo",
        }

        mock_response = MagicMock()
        mock_response.raise_for_status = MagicMock()
        mock_response.json.return_value = {
            "id_token": "header.payload.sig",
            "access_token": "opaque-access",
        }
        mock_client = AsyncMock()
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = False
        mock_client.post.return_value = mock_response
        mock_client_cls.return_value = mock_client

        with (
            patch("terrapod.auth.connectors.oidc.authlib_jwt.decode") as mock_decode,
            patch.object(connector, "_fetch_userinfo", new_callable=AsyncMock) as mock_userinfo,
        ):
            mock_decode.return_value = _FakeJwtClaims(
                {
                    "sub": "user-1",
                    "email": "user@example.com",
                    "email_verified": True,
                    "exp": 9999999999,
                }
            )
            mock_userinfo.return_value = {}

            await connector.handle_callback(
                callback_url="https://terrapod.example.com/api/terrapod/v1/auth/callback",
                code="auth-code",
                code_verifier="upstream-verifier-abc",
            )

        posted = mock_client.post.call_args
        assert posted is not None
        token_data = posted.kwargs["data"]
        assert token_data["code_verifier"] == "upstream-verifier-abc"


class TestVouchedIdentity:
    """The email claim is the principal, so the IdP must vouch for it.

    These drive the real ``handle_callback`` rather than the guard helper: the
    whole point of GHSA-3m8x-ff8g-7x8c is that the callback path accepted whatever
    the claims contained, so a test that called the guard directly would keep
    passing if the callback stopped calling it.
    """

    def _connector(self, **overrides) -> OIDCConnector:
        cfg = {
            "name": "test-idp",
            "issuer_url": "https://idp.example.com",
            "client_id": "client-123",
            "client_secret": "secret",
        }
        cfg.update(overrides)
        return OIDCConnector(OIDCProviderConfig(**cfg))

    async def _callback(self, connector: OIDCConnector, claims: dict):
        """Drive handle_callback with `claims`, returning the identity it built."""
        with (
            patch.object(OIDCConnector, "_ensure_discovery", new_callable=AsyncMock) as disco,
            patch.object(OIDCConnector, "_ensure_jwks", new_callable=AsyncMock),
            patch("terrapod.auth.connectors.oidc.httpx.AsyncClient") as client_cls,
            patch("terrapod.auth.connectors.oidc.authlib_jwt.decode") as decode,
            patch.object(connector, "_fetch_userinfo", new_callable=AsyncMock) as userinfo,
        ):
            disco.return_value = {
                "issuer": "https://idp.example.com",
                "token_endpoint": "https://idp.example.com/oauth2/token",
            }
            response = MagicMock()
            response.raise_for_status = MagicMock()
            response.json.return_value = {"id_token": "h.p.s", "access_token": "opaque"}
            client = AsyncMock()
            client.__aenter__.return_value = client
            client.__aexit__.return_value = False
            client.post.return_value = response
            client_cls.return_value = client
            decode.return_value = _FakeJwtClaims(claims)
            userinfo.return_value = {}

            return await connector.handle_callback(
                callback_url="https://terrapod.example.com/api/v1/auth/callback",
                code="auth-code",
                code_verifier="verifier",
            )

    async def test_a_verified_email_is_accepted(self):
        identity = await self._callback(
            self._connector(),
            {"sub": "user-1", "email": "user@example.com", "email_verified": True},
        )
        assert identity.email == "user@example.com"
        assert identity.subject == "user-1"

    async def test_email_verified_true_as_a_string_is_accepted(self):
        # Some IdPs send the claim as a JSON string rather than a boolean.
        identity = await self._callback(
            self._connector(),
            {"sub": "user-1", "email": "user@example.com", "email_verified": "true"},
        )
        assert identity.email == "user@example.com"

    async def test_an_explicitly_unverified_email_is_refused(self):
        with pytest.raises(ValueError, match="email_verified"):
            await self._callback(
                self._connector(),
                {"sub": "user-1", "email": "victim@example.com", "email_verified": False},
            )

    async def test_an_explicitly_unverified_email_is_refused_even_when_not_required(self):
        """`require_email_verified=false` relaxes ABSENT, never an explicit false.

        The relaxation exists for an IdP that verifies email but omits the claim.
        An IdP that actively reports the address as unverified is a different
        thing, and no configuration should make Terrapod trust it.
        """
        with pytest.raises(ValueError, match="email_verified"):
            await self._callback(
                self._connector(require_email_verified=False),
                {"sub": "user-1", "email": "victim@example.com", "email_verified": False},
            )

    async def test_the_string_false_is_refused(self):
        # Truthy to Python, so a bool() check would have accepted it.
        with pytest.raises(ValueError, match="email_verified"):
            await self._callback(
                self._connector(),
                {"sub": "user-1", "email": "victim@example.com", "email_verified": "false"},
            )

    async def test_an_absent_claim_is_refused_by_default(self):
        with pytest.raises(ValueError, match="email_verified"):
            await self._callback(
                self._connector(),
                {"sub": "user-1", "email": "user@example.com"},
            )

    async def test_an_absent_claim_is_accepted_when_the_provider_opts_out(self):
        identity = await self._callback(
            self._connector(require_email_verified=False),
            {"sub": "user-1", "email": "user@example.com"},
        )
        assert identity.email == "user@example.com"

    async def test_a_missing_email_is_refused(self):
        """Otherwise every such user collapses into one empty principal."""
        with pytest.raises(ValueError, match="email"):
            await self._callback(
                self._connector(require_email_verified=False),
                {"sub": "user-1", "email_verified": True},
            )

    async def test_a_missing_subject_is_refused(self):
        """`sub` is mandatory in OIDC and is the half that survives an email change."""
        with pytest.raises(ValueError, match="sub"):
            await self._callback(
                self._connector(),
                {"email": "user@example.com", "email_verified": True},
            )


@pytest.fixture(scope="module")
def _vt_keypair():
    from cryptography.hazmat.primitives.asymmetric import rsa

    # 2048 is ample for a throwaway test key and ~9x faster to generate than the 4096
    # the issuer mints; module-scoped so the whole file pays for one.
    # nosemgrep: python.cryptography.security.insufficient-rsa-key-size.insufficient-rsa-key-size
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(scope="module")
def _vt_pem(_vt_keypair):
    from cryptography.hazmat.primitives import serialization

    return _vt_keypair.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()


@pytest.fixture(scope="module")
def _vt_jwks(_vt_keypair):
    from authlib.jose import JsonWebKey
    from cryptography.hazmat.primitives import serialization

    pub_pem = _vt_keypair.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    d = JsonWebKey.import_key(pub_pem).as_dict()
    d["kid"] = "test-kid"
    d["alg"] = "RS256"
    return {"keys": [d]}


class TestVerifyToken:
    """`verify_token` is the gate a federated caller is authenticated by (#2782).

    Driven against REAL keys and REAL JWTs rather than a mocked decoder, because the
    property that matters is that a forged or mis-audienced token is REFUSED. A test
    that mocks `authlib_jwt.decode` asserts only that we called it.
    """

    @staticmethod
    def _token(pem: str, *, iss: str, aud: str, extra: dict | None = None) -> str:
        import time

        import jwt as pyjwt

        now = int(time.time())
        claims = {"iss": iss, "aud": aud, "sub": "svc", "iat": now, "exp": now + 300}
        claims.update(extra or {})
        return pyjwt.encode(claims, pem, algorithm="RS256", headers={"kid": "test-kid"})

    @pytest.fixture
    def connector(self) -> OIDCConnector:
        return OIDCConnector(
            OIDCProviderConfig(
                name="test-idp",
                issuer_url="https://idp.example.com",
                client_id="client-123",
                client_secret="secret",
                scopes=["openid"],
            )
        )

    def _patched(self, connector, _vt_jwks):
        return (
            patch.object(
                OIDCConnector,
                "_ensure_discovery",
                new_callable=AsyncMock,
                return_value={"issuer": "https://idp.example.com"},
            ),
            patch.object(
                OIDCConnector, "_ensure_jwks", new_callable=AsyncMock, return_value=_vt_jwks
            ),
        )

    async def test_a_valid_token_returns_its_claims(self, connector, _vt_jwks, _vt_pem):
        d, j = self._patched(connector, _vt_jwks)
        with d, j:
            claims = await connector.verify_token(
                self._token(_vt_pem, iss="https://idp.example.com", aud="client-123")
            )
        assert claims["sub"] == "svc"

    async def test_a_forged_signature_RAISES_rather_than_returning_empty(
        self, connector, _vt_jwks, _vt_pem
    ):
        """The property the whole design rests on. A verifier that answered `{}` on a bad
        signature would make a forged token and a claim-less one indistinguishable."""
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa

        # nosemgrep: python.cryptography.security.insufficient-rsa-key-size.insufficient-rsa-key-size
        other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        other_pem = other.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode()
        d, j = self._patched(connector, _vt_jwks)
        with d, j, pytest.raises(ValueError, match="Token validation failed"):
            await connector.verify_token(
                self._token(other_pem, iss="https://idp.example.com", aud="client-123")
            )

    async def test_a_wrong_issuer_is_refused(self, connector, _vt_jwks, _vt_pem):
        d, j = self._patched(connector, _vt_jwks)
        with d, j, pytest.raises(ValueError, match="Token validation failed"):
            await connector.verify_token(
                self._token(_vt_pem, iss="https://evil.example", aud="client-123")
            )

    async def test_a_wrong_audience_is_refused(self, connector, _vt_jwks, _vt_pem):
        d, j = self._patched(connector, _vt_jwks)
        with d, j, pytest.raises(ValueError, match="Token validation failed"):
            await connector.verify_token(
                self._token(_vt_pem, iss="https://idp.example.com", aud="someone-else")
            )

    async def test_the_audience_is_overridable_for_a_federated_caller(
        self, connector, _vt_jwks, _vt_pem
    ):
        """A federated caller presents a token minted for an audience THIS deployment
        chose, not for a client registration — so the default must be overridable."""
        d, j = self._patched(connector, _vt_jwks)
        with d, j:
            claims = await connector.verify_token(
                self._token(_vt_pem, iss="https://idp.example.com", aud="https://tp.example"),
                audience="https://tp.example",
            )
        assert claims["sub"] == "svc"

    async def test_the_issuer_comes_from_discovery_not_the_configured_value(
        self, connector, _vt_jwks, _vt_pem
    ):
        """Checked against what the provider says it is, rather than a string we hold."""
        with (
            patch.object(
                OIDCConnector,
                "_ensure_discovery",
                new_callable=AsyncMock,
                return_value={"issuer": "https://actual.example.com"},
            ),
            patch.object(
                OIDCConnector, "_ensure_jwks", new_callable=AsyncMock, return_value=_vt_jwks
            ),
        ):
            claims = await connector.verify_token(
                self._token(_vt_pem, iss="https://actual.example.com", aud="client-123")
            )
            assert claims["sub"] == "svc"


class TestVerifyTokenIsTheOneProducer:
    def test_handle_callback_verifies_through_verify_token(self):
        """One producer: if `handle_callback` grows its own inline decode again, the
        issuer/audience rule has two writers and they drift."""
        import ast
        import inspect
        import pathlib

        from terrapod.auth.connectors import oidc as mod

        src = pathlib.Path(inspect.getfile(mod)).read_text()
        tree = ast.parse(src)
        fn = next(
            n
            for n in ast.walk(tree)
            if isinstance(n, ast.AsyncFunctionDef) and n.name == "handle_callback"
        )
        calls = [
            n.func.attr
            for n in ast.walk(fn)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
        ]
        assert "verify_token" in calls, "handle_callback must go through verify_token"
        body = ast.get_source_segment(src, fn) or ""
        assert "authlib_jwt.decode" not in body, (
            "handle_callback decodes inline again — that is a second producer of the "
            "issuer/audience rule"
        )
