"""A `claims_to_roles` grant has to reach the token, not just the session.

`process_login` merges three sources -- IdP groups, `claims_to_roles`, and the
assignment tables -- and `_resolve_user_roles`, which is what every API token
resolves through, read the assignment tables alone. So a deployment that grants
`admin` with a claims rule (one of the two deliberate paths `rbac.md` names, and
the one an operator reaches for when their IdP group cannot grant it) got an
admin console and a token that was not admin, silently.

The fix: login records what sources 1 and 2 derived, keyed per (provider,
subject) and expiring with the idle window, and `_resolve_user_roles` unions it
in. These tests were `xfail(strict=True)` while the approach was being agreed;
the markers came off with the change.

The scoping tests are the load-bearing half. A new role source read by the token
path is the shape of `GHSA-3m8x-ff8g-7x8c` -- roles keyed on an address rather
than on an identity -- so both of its keys are held here, and so is the floor
from `GHSA-22vg-4g2w-7w34`, which this must not route around.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from terrapod.api.dependencies import _resolve_user_roles
from terrapod.auth.sso import AuthenticatedIdentity
from terrapod.config import ClaimsToRolesMapping, settings
from terrapod.services import role_change_propagation
from terrapod.services.sso_service import process_login
from tests.fake_redis import FakeRedis

PROVIDER = "okta"
EMAIL = "operator@example.com"
SUBJECT = "user-123"
RULE = ClaimsToRolesMapping(claim="groups", value="platform-engineering", roles=["admin"])
CLAIMS = {"groups": ["platform-engineering"]}
IDLE_DAYS = 7


class _NoAssignments:
    """The deployment under test: the grant is the claims rule, so neither
    assignment table has a row. That is the whole point -- an operator who
    followed `rbac.md` and wrote a claims rule has nothing in these tables."""

    async def execute(self, stmt):
        result = MagicMock()
        result.all.return_value = []
        result.scalars.return_value.all.return_value = []
        return result

    async def commit(self):
        return None


@pytest.fixture
def db():
    return _NoAssignments()


@pytest.fixture
def redis(monkeypatch) -> FakeRedis:
    """One fake, reached by every module in the round trip.

    `derived_roles` and `_resolve_user_roles` both import the factory per call,
    so patching it at the source covers them. `role_change_propagation` binds it
    at import and needs its own, as its own tests already do.
    """
    fake = FakeRedis()
    monkeypatch.setattr("terrapod.redis.client.get_redis_client", lambda: fake)
    monkeypatch.setattr(role_change_propagation, "get_redis_client", lambda: fake)
    monkeypatch.setattr(settings.auth, "bound_token_idle_days", IDLE_DAYS)
    return fake


async def _login(db, *, groups=None, claims=CLAIMS, rules=(RULE,), subject=SUBJECT, email=EMAIL):
    identity = AuthenticatedIdentity(
        provider_name=PROVIDER,
        subject=subject,
        email=email,
        groups=list(groups or []),
        raw_claims=claims,
    )
    with (
        patch("terrapod.services.sso_service.mark_user_seen"),
        patch("terrapod.services.sso_service.record_recent_user"),
    ):
        return await process_login(db=db, identity=identity, claims_rules=list(rules))


async def _token_roles(db, *, provider=PROVIDER, subject=SUBJECT, email=EMAIL):
    return await _resolve_user_roles(db, email, provider, subject)


class TestTheGrantReachesBothPaths:
    async def test_the_session_gets_admin_from_the_claims_rule(self, db, redis):
        """The half that always worked; it anchors the comparison."""
        assert "admin" in (await _login(db)).roles

    async def test_a_token_for_the_same_principal_also_gets_admin(self, db, redis):
        await _login(db)
        assert "admin" in await _token_roles(db)

    async def test_the_two_paths_agree_for_the_same_principal(self, db, redis):
        """Stated as the invariant, because the defect was the disagreement
        rather than either value on its own."""
        session_roles = set((await _login(db)).roles)
        token_roles = set(await _token_roles(db))
        assert not (session_roles - token_roles), (
            f"the session holds roles the token cannot: {sorted(session_roles - token_roles)}"
        )

    async def test_a_prefixed_idp_group_reaches_the_token_too(self, db, redis):
        """Source 1 had the same gap, and is the commoner grant."""
        await _login(db, groups=["deployer"], claims={}, rules=())
        assert "deployer" in await _token_roles(db)


class TestTheNewSourceIsKeyedOnTheIdentity:
    """GHSA-3m8x-ff8g-7x8c was role state keyed on an address. A second store
    read by the token path has to carry both halves of the identity or it is the
    same hole with a new name."""

    async def test_another_providers_login_does_not_grant_here(self, db, redis):
        await _login(db)
        assert "admin" not in await _token_roles(db, provider="weak-idp")

    async def test_another_subject_at_the_same_provider_does_not_grant(self, db, redis):
        """Two principals can share an address at one provider -- that is the
        whole reason assignments can pin to a subject."""
        await _login(db)
        assert "admin" not in await _token_roles(db, subject="someone-else")

    async def test_a_token_with_no_recorded_subject_does_not_inherit(self, db, redis):
        """Fail-closed, matching how an unknown subject meets a pinned
        assignment: it does not match it."""
        await _login(db)
        assert "admin" not in await _token_roles(db, subject=None)

    async def test_a_token_with_no_provider_still_resolves_to_nothing(self, db, redis):
        await _login(db)
        assert await _resolve_user_roles(db, EMAIL, None, SUBJECT) == ["everyone"]


class TestTheIdpGroupFloorStillHolds:
    async def test_a_group_named_admin_does_not_reach_the_token(self, db, redis):
        """`GHSA-22vg-4g2w-7w34` refuses platform roles from an IdP group at
        login. Caching what login derived must not become the way around it."""
        await _login(db, groups=["admin"], claims={}, rules=())
        assert "admin" not in await _token_roles(db)


class TestStalenessIsBoundedByTheIdleWindow:
    async def test_the_derived_roles_expire_with_the_window(self, db, redis):
        """The bound that makes caching a decision acceptable: the same window
        after which a user-bound token is rejected for an idle owner."""
        await _login(db)
        assert "admin" in await _token_roles(db)

        redis.advance(IDLE_DAYS * 86400 + 1)
        assert "admin" not in await _token_roles(db)

    async def test_a_later_login_replaces_rather_than_merges(self, db, redis):
        """A revoked claim has to disappear, so the slot is written whole."""
        await _login(db)
        assert "admin" in await _token_roles(db)

        await _login(db, claims={"groups": ["nothing-mapped"]})
        assert "admin" not in await _token_roles(db)

    async def test_nothing_is_written_when_idle_rejection_is_disabled(self, db, redis, monkeypatch):
        """With no idle window there is no bound on staleness, so a role that
        outlived its grant would never expire. Resolve from assignments instead."""
        monkeypatch.setattr(settings.auth, "bound_token_idle_days", 0)
        await _login(db)
        assert "admin" not in await _token_roles(db)
