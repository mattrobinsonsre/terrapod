"""A `terraform login` token keeps the roles its SSO login granted.

The SSO callback resolves roles from IdP groups, `claims_to_roles`, and stored
assignments. The token minted from that login used to resolve from stored
assignments only, so a user made admin by a `claims_to_roles` rule was admin in the
browser and `everyone` on the CLI.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from terrapod.api.dependencies import _live_sso_roles, resolve_api_token_roles
from terrapod.auth.sso import AuthenticatedIdentity
from terrapod.config import ClaimsToRolesMapping
from terrapod.services.sso_service import process_login

ADMIN_RULE = ClaimsToRolesMapping(claim="groups", value="platform-engineering", roles=["admin"])


def _token(**overrides) -> SimpleNamespace:
    fields = {
        "kind": "interactive",
        "bound_to": "user@example.com",
        "identity_provider": "okta",
        "identity_subject": "user-123",
        "sso_roles": ["admin", "dev"],
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


class TestLiveSsoRoles:
    @patch("terrapod.api.dependencies.provider_claims_rules", return_value=[ADMIN_RULE])
    def test_roles_the_provider_still_grants_are_kept(self, _rules):
        assert _live_sso_roles(_token()) == ["admin", "dev"]

    @patch("terrapod.api.dependencies.provider_claims_rules", return_value=[])
    def test_a_platform_role_whose_rule_was_removed_is_dropped(self, _rules):
        assert _live_sso_roles(_token()) == ["dev"]

    @patch("terrapod.api.dependencies.provider_claims_rules", return_value=None)
    def test_nothing_survives_once_the_provider_is_gone(self, _rules):
        assert _live_sso_roles(_token()) == []

    @patch("terrapod.api.dependencies.provider_claims_rules", return_value=[ADMIN_RULE])
    def test_a_local_token_carries_none(self, _rules):
        assert _live_sso_roles(_token(identity_provider="local")) == []

    @patch("terrapod.api.dependencies.provider_claims_rules", return_value=[ADMIN_RULE])
    def test_a_service_token_carries_none(self, _rules):
        assert _live_sso_roles(_token(kind="service_bound")) == []

    @patch("terrapod.api.dependencies.provider_claims_rules", return_value=[ADMIN_RULE])
    def test_a_token_minted_before_the_column_carries_none(self, _rules):
        assert _live_sso_roles(_token(sso_roles=None)) == []


class TestResolveApiTokenRoles:
    @patch("terrapod.api.dependencies.provider_claims_rules", return_value=[ADMIN_RULE])
    @patch("terrapod.api.dependencies._resolve_user_roles", new_callable=AsyncMock)
    async def test_sso_roles_are_added_to_stored_assignments(self, resolve, _rules):
        resolve.return_value = ["everyone", "reader"]
        roles = await resolve_api_token_roles(AsyncMock(), _token())
        assert roles == ["admin", "dev", "everyone", "reader"]

    @patch("terrapod.api.dependencies._resolve_user_roles", new_callable=AsyncMock)
    async def test_an_unbound_token_has_no_roles(self, resolve):
        assert await resolve_api_token_roles(AsyncMock(), _token(bound_to=None)) == []
        resolve.assert_not_called()


class TestProcessLoginSeparatesSsoRoles:
    @patch("terrapod.services.sso_service.mark_user_seen")
    @patch("terrapod.services.sso_service.record_recent_user")
    async def test_sso_roles_exclude_stored_assignments(self, _rec, _mark):
        db = AsyncMock(spec=AsyncSession)
        role_result = MagicMock()
        role_result.scalars.return_value.all.return_value = ["reader"]
        platform_result = MagicMock()
        platform_result.scalars.return_value.all.return_value = ["audit"]
        db.execute.side_effect = [role_result, platform_result]

        result = await process_login(
            db=db,
            identity=AuthenticatedIdentity(
                provider_name="okta",
                subject="user-123",
                email="user@example.com",
                display_name="User",
                groups=["dev"],
                raw_claims={"groups": ["platform-engineering"]},
            ),
            claims_rules=[ADMIN_RULE],
        )

        assert result.sso_roles == ["admin", "dev"]
        assert set(result.roles) >= {"admin", "dev", "reader", "audit"}


@pytest.mark.parametrize(
    "module", ["terrapod.api.routers.package_cache", "terrapod.services.oci.auth"]
)
def test_every_token_path_uses_the_shared_resolver(module):
    import importlib
    import inspect

    source = inspect.getsource(importlib.import_module(module))
    assert "resolve_api_token_roles" in source
