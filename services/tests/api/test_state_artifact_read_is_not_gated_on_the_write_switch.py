"""The runner's state download decrypts whenever encryption is CONFIGURED (#2832).

`encryption.state_enabled: false` turns state WRITES off while leaving the
columns enveloped, and it is a supported steady state rather than a migration.
So a deployment that once wrote state with encryption on still holds TPENC1
ciphertext for every state version written back then.

`GET /runs/{id}/artifacts/state` was the one state read in the tree gated on the
WRITE predicate (`state_encryption_active()`), which in that configuration
redirects the runner straight at one of those ciphertext objects -- and `tofu`
cannot parse it. Every other `decrypt_state_bytes` call site in the tree is
unconditional, deliberately, because the function branches on the blob's own
TPENC1 magic and passes plaintext through unchanged.

The branch is therefore on `enabled`, and these tests pin the distinction: the
zero-copy redirect survives only where encryption is not configured at all.
"""

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from terrapod.api.app import create_application as create_app
from terrapod.api.dependencies import AuthenticatedUser, get_current_user
from terrapod.db.session import get_db

_BASE = "http://testserver"
_CIPHERTEXT = b"TPENC1" + b"\x00" * 32
_PLAINTEXT = b'{"version": 4, "serial": 1}'


def _runner_user(run_id: uuid.UUID) -> AuthenticatedUser:
    return AuthenticatedUser(
        email="runner",
        display_name="Runner Job",
        roles=["everyone"],
        provider_name="runner_token",
        auth_method="runner_token",
        run_id=str(run_id),
    )


def _app_for(run_id: uuid.UUID, ws_id: uuid.UUID):
    run = MagicMock()
    run.id = run_id
    run.workspace_id = ws_id
    sv = MagicMock()
    sv.id = uuid.uuid4()

    # AsyncMock, not MagicMock: the audit middleware awaits the session too, and
    # a bare MagicMock attribute is not awaitable. `_get_run` uses db.get(Run, id)
    # while the state-version lookup uses db.execute -- different call sites.
    db = AsyncMock()
    db.get.return_value = run
    result = MagicMock()
    result.scalar_one_or_none.return_value = sv
    db.execute.return_value = result
    app = create_app()
    app.dependency_overrides[get_current_user] = lambda: _runner_user(run_id)
    app.dependency_overrides[get_db] = lambda: db
    return app


class _Enc:
    """Only the attribute the route reads."""

    def __init__(self, enabled: bool) -> None:
        self.enabled = enabled


async def _download(*, configured: bool, stored: bytes):
    """Drive the route with encryption configured or not, and assert nothing else."""
    run_id, ws_id = uuid.uuid4(), uuid.uuid4()
    app = _app_for(run_id, ws_id)

    storage = MagicMock()
    storage.get = AsyncMock(return_value=stored)
    storage.presigned_get_url = AsyncMock(return_value=MagicMock(url="https://store/signed"))

    with (
        patch("terrapod.api.routers.run_artifacts.get_storage", return_value=storage),
        patch("terrapod.crypto.service.get_encryption", return_value=_Enc(configured)),
        patch(
            "terrapod.crypto.state.decrypt_state_bytes",
            AsyncMock(side_effect=lambda b: _PLAINTEXT if b.startswith(b"TPENC1") else b),
        ),
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url=_BASE) as client:
            resp = await client.get(
                f"/api/v1/runs/{run_id}/artifacts/state", follow_redirects=False
            )
    return resp, storage


class TestTheReadIsNotGatedOnTheWriteSwitch:
    @pytest.mark.asyncio
    async def test_ciphertext_is_decrypted_when_encryption_is_configured(self) -> None:
        """THE REGRESSION. `state_enabled: false` leaves `enabled` true, and the
        objects written earlier are still ciphertext -- so the route must proxy
        and decrypt rather than redirect, whatever the write switch now says."""
        resp, storage = await _download(configured=True, stored=_CIPHERTEXT)
        assert resp.status_code == 200, (
            "A runner was redirected to a raw TPENC1 object: tofu cannot parse it. "
            "The branch must be on encryption.enabled, not state_encryption_active()."
        )
        assert resp.content == _PLAINTEXT
        storage.presigned_get_url.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_new_plaintext_passes_through_unchanged(self) -> None:
        """With the write switch off, newly written state is plaintext -- and the
        proxy must not corrupt it. `decrypt_state_bytes` is a pass-through for a
        blob with no TPENC1 magic, which is what makes one branch serve both."""
        resp, _ = await _download(configured=True, stored=_PLAINTEXT)
        assert resp.status_code == 200
        assert resp.content == _PLAINTEXT

    @pytest.mark.asyncio
    async def test_the_zero_copy_redirect_survives_when_encryption_is_off(self) -> None:
        """The common case keeps its presigned redirect: no object is ever
        ciphertext, so proxying every state download would be pure cost."""
        resp, storage = await _download(configured=False, stored=_PLAINTEXT)
        assert resp.status_code == 302
        assert resp.headers["location"] == "https://store/signed"
        storage.get.assert_not_awaited()
