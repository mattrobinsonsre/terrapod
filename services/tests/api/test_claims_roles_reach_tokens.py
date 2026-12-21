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
from terrapod.config import ClaimsToRolesMapping, OIDCProviderConfig, settings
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


def _configure_provider(monkeypatch, rules=(RULE,)) -> None:
    """Register PROVIDER in config -- which a real login already implies.

    The token path re-checks a derived PLATFORM role against the provider's LIVE
    claims rules (#2916 item 2), so a test that stores `admin` and reads it back
    has to put the provider in config. A login at a provider that is not
    configured cannot happen; a provider that has LEFT config is precisely what
    the check exists to catch, and is exercised below.
    """
    monkeypatch.setattr(
        settings.auth.sso,
        "oidc",
        [
            OIDCProviderConfig(
                name=PROVIDER,
                issuer_url="https://okta.example.com",
                client_id="terrapod",
                claims_to_roles=list(rules),
            )
        ],
    )


@pytest.fixture(autouse=True)
def provider_configured(monkeypatch):
    _configure_provider(monkeypatch)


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

    async def test_a_sibling_subjects_login_does_not_extend_this_one(self, db, redis):
        """#2916 item 1. These were one key per ADDRESS holding a map of
        principals, so `SET ... EX` rewrote the expiry of every slot under it --
        a sibling subject logging in kept a demoted principal's roles alive
        indefinitely. One key per principal is what makes the TTL mean what the
        module says it means."""
        await _login(db)
        redis.advance(IDLE_DAYS * 86400 - 10)

        # A second principal at the same address, logging in near the end of the
        # first one's window. Under the old shape this reset the first's expiry.
        await _login(db, subject="someone-else")

        redis.advance(20)
        assert "admin" not in await _token_roles(db)
        assert "admin" in await _token_roles(db, subject="someone-else")

    async def test_nothing_is_written_when_idle_rejection_is_disabled(self, db, redis, monkeypatch):
        """With no idle window there is no bound on staleness, so a role that
        outlived its grant would never expire. Resolve from assignments instead."""
        monkeypatch.setattr(settings.auth, "bound_token_idle_days", 0)
        await _login(db)
        assert "admin" not in await _token_roles(db)


class TestLiveConfigIsRecheckedOnRead:
    """#2916 item 2, taken from @wnaveed5's alternative in #2912.

    `admin` and `audit` can ONLY have come from a claims rule, because source 1
    refuses them (`GHSA-22vg-4g2w-7w34`). So for those two the configured rules
    are an exact statement of what is still grantable, and a revoked rule stops
    applying without waiting for the owner's next login. A custom role may have
    come from an IdP group, which configuration says nothing about, so it must
    NOT be held to the same check.

    The 60s resolution cache sits in FRONT of this, so the effect reaches a
    token within that window rather than instantly -- which is why these advance
    the clock past it rather than reading straight back.
    """

    async def test_removing_the_rule_revokes_admin_without_a_new_login(
        self, db, redis, monkeypatch
    ):
        await _login(db)
        assert "admin" in await _token_roles(db)

        _configure_provider(monkeypatch, rules=())
        redis.advance(61)
        assert "admin" not in await _token_roles(db)

    async def test_removing_the_provider_revokes_everything_it_derived(
        self, db, redis, monkeypatch
    ):
        await _login(db, groups=["deployer"], claims={}, rules=())
        assert "deployer" in await _token_roles(db)

        monkeypatch.setattr(settings.auth.sso, "oidc", [])
        redis.advance(61)
        assert "deployer" not in await _token_roles(db)

    async def test_a_custom_role_is_not_held_to_the_claims_config(self, db, redis, monkeypatch):
        """The direction that would break the other half of the fix: a
        group-derived role appears in no rule, so dropping what the rules do not
        name would kill every one of them on the first read."""
        await _login(db, groups=["deployer"], claims={}, rules=())
        _configure_provider(monkeypatch, rules=())
        redis.advance(61)
        assert "deployer" in await _token_roles(db)
