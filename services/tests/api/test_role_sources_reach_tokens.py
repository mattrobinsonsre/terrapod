"""Every source a login merges has to be reachable from the token path.

#2911 was one source that was not. `process_login` merges three -- IdP groups,
`claims_to_roles`, and the assignment tables -- and `_resolve_user_roles`, which
every API token resolves through, read only the third. The first two exist only
at login, so a grant made with either reached a session and not a token.

`test_both_role_resolvers_agree.py` holds the two resolvers to the same matching
rule over the assignment TABLES, on the reasoning that a rule applied in one and
not the other is a hole. That gate is about the source they share; this one is
about the property that was actually missing, which no behavioural test of a
single source can state: **whatever a login can derive, a token for the same
principal can reach.**

The structural half is the one that earns its keep. A source 4 added AFTER
`process_login` captures what it derived would be session-only again -- the
defect, returning, with every behavioural test here still green because none of
them knows about source 4. So the capture's POSITION among the role mutations is
asserted, not just its existence.
"""

from __future__ import annotations

import ast
import inspect
from unittest.mock import MagicMock, patch

import pytest

from terrapod.api.dependencies import _resolve_user_roles
from terrapod.auth.sso import AuthenticatedIdentity
from terrapod.config import ClaimsToRolesMapping, OIDCProviderConfig, settings
from terrapod.services import role_change_propagation, sso_service
from terrapod.services.sso_service import process_login
from tests.fake_redis import FakeRedis

PROVIDER = "okta"
EMAIL = "operator@example.com"
SUBJECT = "user-123"
IDLE_DAYS = 7

#: One role per source, so a failure names which source was dropped.
GROUP_ROLE = "from-group"
CLAIMS_ROLE = "from-claims"
ASSIGNED_ROLE = "from-assignment"

RULE = ClaimsToRolesMapping(claim="groups", value="mapped-group", roles=[CLAIMS_ROLE])


class _Assignments:
    """A DB returning the same custom-role row to both assignment queries."""

    def __init__(self, roles: list[str]):
        self._roles = roles

    async def execute(self, stmt):
        result = MagicMock()
        result.all.return_value = [(r,) for r in self._roles]
        result.scalars.return_value.all.return_value = list(self._roles)
        return result

    async def commit(self):
        return None


@pytest.fixture
def redis(monkeypatch) -> FakeRedis:
    fake = FakeRedis()
    monkeypatch.setattr("terrapod.redis.client.get_redis_client", lambda: fake)
    monkeypatch.setattr(role_change_propagation, "get_redis_client", lambda: fake)
    monkeypatch.setattr(settings.auth, "bound_token_idle_days", IDLE_DAYS)
    monkeypatch.setattr(
        settings.auth.sso,
        "oidc",
        [
            OIDCProviderConfig(
                name=PROVIDER,
                issuer_url="https://okta.example.com",
                client_id="terrapod",
                claims_to_roles=[RULE],
            )
        ],
    )
    return fake


async def _login(db):
    """One login carrying a grant from each of the three sources at once."""
    identity = AuthenticatedIdentity(
        provider_name=PROVIDER,
        subject=SUBJECT,
        email=EMAIL,
        groups=[GROUP_ROLE],
        raw_claims={"groups": ["mapped-group"]},
    )
    with (
        patch("terrapod.services.sso_service.mark_user_seen"),
        patch("terrapod.services.sso_service.record_recent_user"),
    ):
        return await process_login(db=db, identity=identity, claims_rules=[RULE])


class TestEverySourceReachesTheTokenPath:
    @pytest.mark.parametrize("role", [GROUP_ROLE, CLAIMS_ROLE, ASSIGNED_ROLE])
    async def test_the_source_reaches_both_the_session_and_the_token(self, redis, role):
        """Parametrised per source so a failure names the one that was dropped,
        rather than reporting a set difference the reader has to decode."""
        db = _Assignments([ASSIGNED_ROLE])
        session_roles = set((await _login(db)).roles)
        assert role in session_roles, f"the login itself did not derive {role}"

        token_roles = set(await _resolve_user_roles(db, EMAIL, PROVIDER, SUBJECT))
        assert role in token_roles, (
            f"{role} reaches the session and not the token -- the #2911 defect, "
            f"for this source. Token resolved: {sorted(token_roles)}"
        )

    async def test_no_session_role_is_unreachable_from_a_token(self, redis):
        """Stated as the invariant rather than per source, so a source added
        later is covered without anybody remembering to extend the list."""
        db = _Assignments([ASSIGNED_ROLE])
        session_roles = set((await _login(db)).roles)
        token_roles = set(await _resolve_user_roles(db, EMAIL, PROVIDER, SUBJECT))
        assert not (session_roles - token_roles), (
            "the session holds roles a token for the same principal cannot: "
            f"{sorted(session_roles - token_roles)}"
        )


class TestTheCaptureStaysAheadOfSourceThree:
    """The structural half. A behavioural test can only know about the sources
    it was written for; this knows about the shape, so a source added on the
    wrong side of the capture fails here rather than shipping session-only."""

    @staticmethod
    def _positions() -> tuple[list[int], int]:
        """Line numbers of every `roles` mutation, and of the capture."""
        tree = ast.parse(inspect.getsource(sso_service))
        fn = next(
            n
            for n in ast.walk(tree)
            if isinstance(n, ast.AsyncFunctionDef) and n.name == "process_login"
        )

        mutations: list[int] = []
        capture: int | None = None
        for node in ast.walk(fn):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr in ("update", "add") and isinstance(node.func.value, ast.Name):
                    if node.func.value.id == "roles":
                        mutations.append(node.lineno)
            if isinstance(node, ast.Assign) and len(node.targets) == 1:
                tgt = node.targets[0]
                if isinstance(tgt, ast.Name) and tgt.id == "derived":
                    capture = node.lineno

        assert capture is not None, (
            "`process_login` no longer captures what it derived into `derived`. "
            "That capture is what the token path reads -- see auth/derived_roles.py."
        )
        return sorted(mutations), capture

    def test_two_sources_are_captured_and_one_is_not(self):
        """Equality, not a floor: a floor cannot see a source being ADDED, which
        is the direction that reintroduces the bug."""
        mutations, capture = self._positions()
        before = [n for n in mutations if n < capture]
        after = [n for n in mutations if n > capture]

        assert (len(before), len(after)) == (2, 1), (
            f"`process_login` mutates `roles` {len(before)} time(s) before the capture "
            f"and {len(after)} after, where this gate expects 2 and 1 (IdP groups and "
            f"claims_to_roles are derived from the identity; the assignment tables are "
            f"read by the token path itself).\n\n"
            f"If you ADDED a source: decide which side it belongs on. Derived from the "
            f"identity -- a claim, a group, anything the IdP asserted -- goes BEFORE the "
            f"capture, or it is session-only and you have reintroduced #2911. Read from "
            f"a table the token path queries itself goes after. Then update this count.\n\n"
            f"If you MOVED the capture, read auth/derived_roles.py first: it must sit "
            f"past the platform-role refusal and before source 3."
        )
