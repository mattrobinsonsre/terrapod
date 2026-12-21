"""Tests for the Slack account-linking signed state (#556)."""

import time
from unittest.mock import patch

import pytest

from terrapod.services import slack_link_service as svc


class FakeRedis:
    def __init__(self):
        self.store: dict[str, str] = {}

    async def set(self, k, v, ex=None, nx=None):
        self.store[k] = v
        return True

    async def getdel(self, k):
        return self.store.pop(k, None)

    async def exists(self, k):
        return 1 if k in self.store else 0


@pytest.mark.asyncio
async def test_state_roundtrip_and_single_use():
    fake = FakeRedis()
    with patch("terrapod.redis.client.get_redis_client", return_value=fake):
        state = await svc.mint_link_state("T123", "U456", "https://hooks.slack/resp")
        team, user, response_url = await svc.verify_and_consume_state(state)
        assert (team, user) == ("T123", "U456")
        assert response_url == "https://hooks.slack/resp"
        # Nonce is burned — a replay must fail.
        with pytest.raises(svc.LinkStateError):
            await svc.verify_and_consume_state(state)


@pytest.mark.asyncio
async def test_tampered_signature_rejected():
    fake = FakeRedis()
    with patch("terrapod.redis.client.get_redis_client", return_value=fake):
        state = await svc.mint_link_state("T1", "U1")
        payload_b64, _sig = state.split(".", 1)
        forged = f"{payload_b64}.{svc._b64u(b'not-the-real-hmac-signature-here!!')}"
        with pytest.raises(svc.LinkStateError):
            await svc.verify_and_consume_state(forged)


@pytest.mark.asyncio
async def test_expired_state_rejected():
    fake = FakeRedis()
    with patch("terrapod.redis.client.get_redis_client", return_value=fake):
        state = await svc.mint_link_state("T1", "U1")
        # Advance time past the TTL so the exp check trips.
        with patch.object(time, "time", return_value=time.time() + svc._STATE_TTL_SECONDS + 10):
            with pytest.raises(svc.LinkStateError):
                await svc.verify_and_consume_state(state)


@pytest.mark.asyncio
async def test_malformed_state_rejected():
    with pytest.raises(svc.LinkStateError):
        await svc.verify_and_consume_state("not-a-valid-token")


@pytest.mark.asyncio
async def test_peek_does_not_consume_the_nonce():
    """The confirm-screen preview reveals the Slack identity WITHOUT burning the
    single-use nonce, so the subsequent confirm can still bind."""
    fake = FakeRedis()
    with patch("terrapod.redis.client.get_redis_client", return_value=fake):
        state = await svc.mint_link_state("T123", "U456", "https://hooks.slack/resp")
        # Peek twice — both succeed, nonce still live.
        assert await svc.peek_link_state(state) == ("T123", "U456")
        assert await svc.peek_link_state(state) == ("T123", "U456")
        # Confirm burns it; a further peek now fails (already used).
        team, user, _ = await svc.verify_and_consume_state(state)
        assert (team, user) == ("T123", "U456")
        with pytest.raises(svc.LinkStateError):
            await svc.peek_link_state(state)


@pytest.mark.asyncio
async def test_peek_rejects_tampered_and_expired():
    fake = FakeRedis()
    with patch("terrapod.redis.client.get_redis_client", return_value=fake):
        state = await svc.mint_link_state("T1", "U1")
        payload_b64, _sig = state.split(".", 1)
        forged = f"{payload_b64}.{svc._b64u(b'not-the-real-hmac-signature-here!!')}"
        with pytest.raises(svc.LinkStateError):
            await svc.peek_link_state(forged)
        with patch.object(time, "time", return_value=time.time() + svc._STATE_TTL_SECONDS + 10):
            with pytest.raises(svc.LinkStateError):
                await svc.peek_link_state(state)


class _ExistingLinkDB:
    """A db whose lookup finds an existing binding, so `create_link` takes its
    re-link branch rather than its create branch."""

    def __init__(self, existing):
        self._existing = existing

    async def execute(self, stmt):
        from unittest.mock import MagicMock

        result = MagicMock()
        result.scalar_one_or_none.return_value = self._existing
        return result

    def add(self, obj):  # pragma: no cover - the create branch is not under test
        raise AssertionError("expected the re-link branch, not a create")

    async def commit(self):
        return None

    async def refresh(self, obj):
        return None


@pytest.mark.asyncio
async def test_relinking_replaces_the_identity_subject():
    """#2919. Re-linking has to REPLACE the subject, not leave the old one.

    A stale subject is worse than an absent one: the binding now names this Slack
    account's new owner by address while still carrying the previous owner's
    identity, so roles derived from the identity would resolve for the person who
    used to hold it. The create branch is covered at the route (#2919 again, in
    `tests/api/test_slack_link.py`); this is the branch a re-link takes.
    """
    from types import SimpleNamespace

    existing = SimpleNamespace(
        terrapod_email="old@example.com",
        identity_provider="okta",
        identity_subject="U-previous-owner",
        linked_via="slash_command",
        linked_at=None,
    )
    link = await svc.create_link(
        _ExistingLinkDB(existing),
        team_id="T123",
        user_id="U456",
        email="new@example.com",
        identity_provider="okta",
        identity_subject="U-new-owner",
    )
    assert link.identity_subject == "U-new-owner", (
        "re-linking left the previous owner's subject in place, so a role derived "
        "from their identity would still resolve for this binding"
    )
    assert link.terrapod_email == "new@example.com"
