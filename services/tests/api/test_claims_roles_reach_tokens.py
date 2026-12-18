"""A `claims_to_roles` grant reaches a session and not a token.

`process_login` merges three sources -- IdP groups, `claims_to_roles`, and the
assignment tables -- and `_resolve_user_roles`, which is what every API token
resolves through, reads the assignment tables alone. So a deployment that grants
`admin` with a claims rule (one of the two deliberate paths `rbac.md` names, and
the one an operator reaches for when their IdP group cannot grant it) gets an
admin console and a token that is not admin.

The docs promise the opposite in three places: an `interactive` token carries
"the owner's full live roles" (`authentication.md`, `api-reference.md`,
`rbac-capabilities.md`).

`test_both_role_resolvers_agree.py` holds the two resolvers to the same matching
rule over the assignment tables. It does not -- and structurally cannot -- say
anything about a source only one of them reads.

The two tests that describe the documented behaviour are `xfail(strict=True)`:
they reproduce the defect rather than gate it, and the strictness is the point --
whichever fix lands, they XPASS and fail the build until the marker comes off
with it.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from terrapod.api.dependencies import _resolve_user_roles
from terrapod.auth.sso import AuthenticatedIdentity
from terrapod.config import ClaimsToRolesMapping
from terrapod.services.sso_service import process_login

PROVIDER = "okta"
EMAIL = "operator@example.com"
RULE = ClaimsToRolesMapping(claim="groups", value="platform-engineering", roles=["admin"])
CLAIMS = {"groups": ["platform-engineering"]}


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


def _redis():
    r = AsyncMock()
    r.get = AsyncMock(return_value=None)
    r.set = AsyncMock()
    return r


@pytest.fixture
def db():
    return _NoAssignments()


@patch("terrapod.services.sso_service.mark_user_seen")
@patch("terrapod.services.sso_service.record_recent_user")
async def test_the_session_gets_admin_from_the_claims_rule(_rec, _mark, db):
    """The established half -- this passes on main, and anchors the comparison."""
    identity = AuthenticatedIdentity(
        provider_name=PROVIDER, subject="user-123", email=EMAIL, groups=[], raw_claims=CLAIMS
    )
    result = await process_login(db=db, identity=identity, claims_rules=[RULE])
    assert "admin" in result.roles


@pytest.mark.xfail(
    strict=True,
    reason="reproduced: a claims_to_roles grant reaches the session and not the token",
)
async def test_a_token_for_the_same_principal_also_gets_admin(db):
    """The gap. `_resolve_user_roles` never sees the claims rule, so the token
    resolves to `everyone` while the console is admin."""
    with patch("terrapod.redis.client.get_redis_client", return_value=_redis()):
        roles = await _resolve_user_roles(db, EMAIL, PROVIDER, "user-123")
    assert "admin" in roles, (
        "a claims_to_roles grant reaches the session and not the token: "
        f"resolved {roles}. An interactive token is documented as carrying the "
        "owner's full live roles."
    )


@pytest.mark.xfail(
    strict=True,
    reason="reproduced: the session resolves roles the token path cannot",
)
@patch("terrapod.services.sso_service.mark_user_seen")
@patch("terrapod.services.sso_service.record_recent_user")
async def test_the_two_paths_agree_for_the_same_principal(_rec, _mark, db):
    """Stated as the invariant rather than as two separate facts, because the
    defect is the disagreement rather than either value on its own."""
    identity = AuthenticatedIdentity(
        provider_name=PROVIDER, subject="user-123", email=EMAIL, groups=[], raw_claims=CLAIMS
    )
    session_roles = set((await process_login(db=db, identity=identity, claims_rules=[RULE])).roles)
    with patch("terrapod.redis.client.get_redis_client", return_value=_redis()):
        token_roles = set(await _resolve_user_roles(db, EMAIL, PROVIDER, "user-123"))

    assert not (session_roles - token_roles), (
        f"the session holds roles the token cannot: {sorted(session_roles - token_roles)}"
    )
