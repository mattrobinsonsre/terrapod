"""Grants cannot be used to acquire privileges nobody deliberately conferred (#2782).

A grant may confer ANY role, `admin` included -- federating into an administrator role is
how a pipeline provisions the platform it runs on, and is what AWS and Vault both allow.
So the thing standing between a workload and platform administration is not a refusal; it
is that **only a platform admin may write a grant**, and the grant's conditions decide
which workload may assume it.

That makes the write boundary the whole of the control, which is why this file now leads
with it. An earlier version refused `admin` outright and leaned on four facts about the
capability sets; the refusal was wrong -- an operator who needs an admin pipeline and
cannot have one puts a static admin token in CI instead, which does not expire, is bound
to no repository or branch, and leaves no issuer in the audit trail. The capability facts
are still asserted below, because they bound what a CUSTOM role can reach and that is a
separate question from what a built-in confers.

What is asserted:

    1. every grant and role WRITE requires the admin platform role  -- THE control
    2. no mutating-verb route is ungated, even where it writes nothing
    3. GRANTABLE_CAPABILITIES and PLATFORM_CAPABILITIES are disjoint
    4. a custom role cannot hold a PLATFORM capability
    5. a built-in role IS nameable by a grant, and resolves to real authority

Fact 3 is load-bearing for 4: adding a platform capability to any axis level map would let
a custom role reach platform administration, with nothing else noticing. Fact 5 is asserted
because it is a REQUIREMENT -- a reader meeting facts 3 and 4 would reasonably conclude the
machinery is meant to withhold administration, and silently losing it would look like
hardening rather than a regression.
"""

import ast
import pathlib

import pytest

from terrapod.api.dependencies import AuthenticatedUser, effective_platform_roles
from terrapod.auth.builtin_roles import BUILTIN_ROLES, is_builtin_role
from terrapod.auth.capabilities import (
    GRANTABLE_CAPABILITIES,
    PLATFORM_CAPABILITIES,
    capabilities_for_builtin,
)

_ROUTERS = pathlib.Path(__file__).resolve().parents[2] / "terrapod" / "api" / "routers"

#: Two floors, each justified on the line immediately above it -- the gate's lookback is
#: two lines, so the second of an adjacent pair needs its own.
#:
#: The other direction is covered exhaustively rather than by an equality: every member of
#: PLATFORM_CAPABILITIES is parametrized below, and disjointness is asserted over the whole
#: of both sets, so the other direction (either set GROWING) is in scope the day a
#: These exist only to catch both sets emptying, which would make disjointness vacuously
#: true; the other direction is the parametrized test, not this number.
_MIN_GRANTABLE = 30
#: As above: the other direction is covered by that same parametrized test.
_MIN_PLATFORM = 10


class TestTheCapabilitySetsCannotOverlap:
    def test_grantable_and_platform_capabilities_are_disjoint(self):
        """THE load-bearing fact. A custom role may hold anything in GRANTABLE; only the
        built-in admin holds anything in PLATFORM. If one capability were ever in both, a
        grant could confer administration of the trust that granted it.
        """
        assert not (GRANTABLE_CAPABILITIES & PLATFORM_CAPABILITIES), sorted(
            GRANTABLE_CAPABILITIES & PLATFORM_CAPABILITIES
        )

    def test_both_sets_are_populated(self):
        """A floor on each, because disjointness is trivially true of an empty set."""
        assert len(GRANTABLE_CAPABILITIES) >= _MIN_GRANTABLE, len(GRANTABLE_CAPABILITIES)
        assert len(PLATFORM_CAPABILITIES) >= _MIN_PLATFORM, len(PLATFORM_CAPABILITIES)

    def test_only_the_builtin_admin_holds_a_platform_capability(self):
        for name in ("audit", "everyone"):
            held = set(capabilities_for_builtin(name)) & PLATFORM_CAPABILITIES
            # audit legitimately holds its own audit-admin capability and nothing else.
            assert held <= {"platform:audit-admin"}, (name, sorted(held))
        assert PLATFORM_CAPABILITIES <= set(capabilities_for_builtin("admin"))


class TestTheRoleBoundaryRefusesAPlatformCapability:
    def test_role_create_validates_against_GRANTABLE_rather_than_a_name_list(self):
        """Derived from the router's source: the refusal must subtract from the grantable
        set, so a capability added to PLATFORM is refused without anyone editing roles.py.
        """
        src = (_ROUTERS / "roles.py").read_text()
        assert "GRANTABLE_CAPABILITIES" in src
        assert "- GRANTABLE_CAPABILITIES" in src or "set(normalized) - GRANTABLE" in src, (
            "role capability validation no longer subtracts from GRANTABLE_CAPABILITIES; "
            "if it now enumerates names, a new platform capability is accepted silently"
        )

    @pytest.mark.parametrize("cap", sorted(PLATFORM_CAPABILITIES))
    def test_no_platform_capability_is_reachable_by_a_custom_role(self, cap):
        assert cap not in GRANTABLE_CAPABILITIES


class TestABuiltinRoleIsNameableAndConfersRealAuthority:
    """The requirement, asserted so losing it reads as the regression it would be."""

    @pytest.mark.parametrize("role", sorted(BUILTIN_ROLES))
    def test_every_builtin_is_in_the_nameable_set(self, role):
        """`_known_roles` unions the roles TABLE with the built-ins. The built-ins have no
        row, so a table-only query refuses all three as "unknown" -- which is how `admin`
        came to be unreachable by a second mechanism after the explicit refusal was lifted.
        """
        tree = ast.parse((_ROUTERS / "oidc_trust.py").read_text())
        fn = next(
            n
            for n in ast.walk(tree)
            if isinstance(n, ast.AsyncFunctionDef) and n.name == "_known_roles"
        )
        # Structural, not a substring: `"BUILTIN_ROLES" in source` is satisfied by the
        # IMPORT line alone, so it passes with the union deleted -- measured, it survived
        # exactly that mutation. The return must actually combine the query with the
        # built-ins, which only reading the expression can establish.
        returns = [n for n in ast.walk(fn) if isinstance(n, ast.Return)]
        assert len(returns) == 1, "unexpected shape for _known_roles"
        names = {n.id for n in ast.walk(returns[0]) if isinstance(n, ast.Name)}
        assert "BUILTIN_ROLES" in names, (
            "_known_roles no longer unions the built-ins into its RETURN, so a grant "
            "cannot name `admin` and federating an administrator pipeline is impossible "
            "again -- which would read as hardening rather than the regression it is"
        )
        assert is_builtin_role(role)

    def test_an_exchanged_token_pinned_to_admin_actually_RESOLVES_to_admin(self):
        """Nameable is not the same as effective. A detached token resolves no live roles
        at all -- it is unbound, so there is no identity to join on -- which means its
        authority comes entirely from the pinned set via `effective_platform_roles`. If
        that view stopped honouring the pin, a grant would confer a role that looks right
        in the API and does nothing, which is the worst of the three outcomes.
        """
        user = AuthenticatedUser(
            email="",
            display_name=None,
            roles=[],
            provider_name="api_token",
            auth_method="api_token",
            identity_provider="oidc-trust:gh",
            identity_subject="repo:o/r",
            kind="service_detached",
            pinned_roles=["admin"],
        )
        assert not user.roles  # unbound: nothing resolves
        assert "admin" in effective_platform_roles(user)

    def test_the_pin_is_the_CEILING_for_a_detached_token(self):
        """`service_detached` returns pinned-only, so a grant naming one role cannot yield
        two. This is what makes the conditions meaningful: the roles are exactly what the
        operator wrote, never a union with anything the subject might separately hold.
        """
        user = AuthenticatedUser(
            email="",
            display_name=None,
            roles=["admin"],  # even if a live set somehow appeared
            provider_name="api_token",
            auth_method="api_token",
            identity_provider="oidc-trust:gh",
            identity_subject="repo:o/r",
            kind="service_detached",
            pinned_roles=["deployer"],
        )
        assert effective_platform_roles(user) == {"deployer"}


class TestEveryGrantAndRoleWriteRequiresTheAdminPlatformRole:
    """Derived from each router's AST, so a route added later is in scope automatically."""

    @staticmethod
    def _routes(module: str) -> dict[str, tuple[str, bool]]:
        """Every mutating-verb route -> (its guard, whether it actually writes).

        The guard is the argument to `Depends(...)`, not `Depends` itself -- taking the
        outer call reports every route as ungated, which reads as a catastrophic finding
        and is a defect in the walker.

        "Writes" is derived from the body rather than from the verb, because a POST is not
        necessarily a mutation: a preview computes what a role WOULD reach and persists
        nothing, so holding it to the same guard as a create would be asserting something
        untrue about it. Deriving it keeps that out of a by-name exemption list.
        """
        tree = ast.parse((_ROUTERS / module).read_text())
        out: dict[str, tuple[str, bool]] = {}
        for node in ast.walk(tree):
            if not isinstance(node, ast.AsyncFunctionDef):
                continue
            if not any(
                isinstance(d, ast.Call)
                and isinstance(d.func, ast.Attribute)
                and d.func.attr in {"post", "patch", "put", "delete"}
                for d in node.decorator_list
            ):
                continue

            guards = {
                arg.id
                for call in ast.walk(node.args)
                if isinstance(call, ast.Call)
                and isinstance(call.func, ast.Name)
                and call.func.id == "Depends"
                for arg in call.args
                if isinstance(arg, ast.Name)
            }
            guard = (
                "require_admin"
                if "require_admin" in guards
                else "require_admin_or_audit"
                if "require_admin_or_audit" in guards
                else "UNGATED"
            )

            writes = any(
                isinstance(n, ast.Call)
                and isinstance(n.func, ast.Attribute)
                and n.func.attr in {"add", "delete", "commit", "flush", "execute"}
                and isinstance(n.func.value, ast.Name)
                and n.func.value.id == "db"
                for n in ast.walk(node)
            )
            out[node.name] = (guard, writes)
        return out

    @pytest.mark.parametrize("module", ["oidc_trust.py", "roles.py"])
    def test_every_route_that_writes_requires_the_admin_platform_role(self, module):
        routes = self._routes(module)
        writing = {fn: g for fn, (g, w) in routes.items() if w}
        # The floor catches the AST walk matching NOTHING -- a decorator spelling it stops
        # recognising -- which would otherwise read as a clean run. The other direction is
        # `require_admin`, so a route added later is in scope without this number moving.
        # The other direction is that loop, not this floor.
        assert len(writing) >= 3, routes  # create, update, delete at minimum
        for fn, guard in writing.items():
            assert guard == "require_admin", (
                f"{module}:{fn} writes but is gated on {guard}. `require_admin_or_audit` "
                "would admit the read-only audit role to a write; UNGATED is worse."
            )

    @pytest.mark.parametrize("module", ["oidc_trust.py", "roles.py"])
    def test_no_mutating_verb_route_is_ungated_even_where_it_writes_nothing(self, module):
        """A preview need not be admin-only, but it must still be gated -- it reports what
        a role would reach across the fleet, which is not public."""
        for fn, (guard, _writes) in self._routes(module).items():
            assert guard != "UNGATED", f"{module}:{fn}"
