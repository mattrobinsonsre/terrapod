"""VCS identity links on real Postgres, with GitLab faked at `httpx.AsyncClient`:
uniqueness, own rows by (email, identity provider), and live roles under the pin."""

from unittest.mock import AsyncMock, patch

import httpx
import pytest
from sqlalchemy import select

from terrapod.api.dependencies import AuthenticatedUser
from terrapod.auth.recent_users import mark_user_seen
from terrapod.db.models import Role, RoleAssignment, User, VCSConnection, VCSIdentityLink
from terrapod.db.session import get_db_session
from terrapod.services import vcs_identity_service as svc

pytestmark = pytest.mark.integration

_HOST = "gitlab.example.com"


def _person(email="alice@example.com", idp="okta", roles=("developers", "everyone")):
    return AuthenticatedUser(
        email=email,
        display_name=None,
        roles=list(roles),
        provider_name=idp,
        auth_method="session",
        identity_provider=idp,
    )


def _gitlab_says(user_id: int, username: str):
    """GitLab's real shapes: the username search carries no `bot`; the user does."""
    listed = {"id": user_id, "username": username, "name": username, "state": "active"}

    def _answer(method, url, **_kw):
        body = [listed] if url.endswith("/users") else {**listed, "bot": False}
        return httpx.Response(200, json=body, request=httpx.Request(method, url))

    def _client(*_a, **_k):
        client = AsyncMock()
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=False)
        client.request = AsyncMock(side_effect=_answer)
        return client

    return patch("httpx.AsyncClient", side_effect=_client)


async def _seed() -> VCSConnection:
    async with get_db_session() as db:
        conn = VCSConnection(
            provider="gitlab",
            name="gl",
            server_url=f"https://{_HOST}/",
            token="glpat-test",
            status="active",
        )
        db.add_all([conn, Role(name="developers"), Role(name="readers")])
        await db.flush()
        db.add_all(
            [
                RoleAssignment(
                    provider_name="okta", email="alice@example.com", role_name="developers"
                ),
                RoleAssignment(
                    provider_name="other", email="alice@example.com", role_name="readers"
                ),
                RoleAssignment(
                    provider_name="okta", email="bob@example.com", role_name="developers"
                ),
            ]
        )
        await db.commit()
        return conn


async def _declare(user, user_id=4242, username="alice"):
    with _gitlab_says(user_id, username):
        async with get_db_session() as db:
            link = await svc.declare(db, user, "gitlab", _HOST, username, ["developers"])
            await db.commit()
            return link


async def test_one_vcs_account_links_once_and_the_second_claimant_learns_nothing(app):
    await _seed()
    link = await _declare(_person())
    assert (link.provider, link.host, link.vcs_user_id) == ("gitlab", _HOST, "4242")

    bob = _person(email="bob@example.com")
    with pytest.raises(svc.AlreadyLinked) as caught:
        await _declare(bob)
    assert "alice" not in str(caught.value)

    async with get_db_session() as db:
        rows = (await db.execute(select(VCSIdentityLink))).scalars().all()
    assert [r.terrapod_email for r in rows] == ["alice@example.com"]


async def test_the_same_address_at_another_idp_can_neither_see_nor_revoke(app):
    await _seed()
    link = await _declare(_person())
    impostor = _person(idp="other", roles=("readers", "everyone"))

    async with get_db_session() as db:
        assert await svc.list_own(db, impostor) == []
        assert await svc.revoke_own(db, impostor, link.id) is None
        assert await svc.revoke_own(db, _person(email="bob@example.com"), link.id) is None

    async with get_db_session() as db:
        assert [x.id for x in await svc.list_own(db, _person())] == [link.id]
        assert (await svc.revoke_own(db, _person(), link.id)).id == link.id

    async with get_db_session() as db:
        assert await db.get(VCSIdentityLink, link.id) is None


async def test_a_resolved_principal_carries_live_roles_from_its_own_idp_only(app):
    conn = await _seed()
    await _declare(_person())
    await mark_user_seen("alice@example.com", 3600)

    async with get_db_session() as db:
        principal = await svc.resolve_principal(db, conn, "4242")
        assert await svc.resolve_principal(db, conn, "9999") is None

    assert principal is not None
    assert principal.kind == "service_bound"
    assert principal.pinned_roles == ["developers"]
    assert "developers" in principal.roles
    assert "readers" not in principal.roles


async def test_a_link_of_a_deactivated_or_idle_owner_resolves_to_nobody(app):
    conn = await _seed()
    await _declare(_person())

    async with get_db_session() as db:
        assert await svc.resolve_principal(db, conn, "4242") is None, "idle: never seen"

    await mark_user_seen("alice@example.com", 3600)
    async with get_db_session() as db:
        db.add(User(email="alice@example.com", display_name="Alice", is_active=False))
        await db.commit()
    async with get_db_session() as db:
        assert await svc.resolve_principal(db, conn, "4242") is None, "deactivated"


async def test_an_inactive_owners_link_is_reported_as_linked_but_inactive(app):
    """Distinct from no link at all, so a commenter is told the truth and cannot
    fall back to the unlinked behaviour."""
    conn = await _seed()
    await _declare(_person())

    async with get_db_session() as db:
        idle = await svc.resolve_commenter(db, conn, "4242")
        nobody = await svc.resolve_commenter(db, conn, "9999")
    assert (idle.linked, idle.principal) == (True, None)
    assert (nobody.linked, nobody.principal) == (False, None)

    await mark_user_seen("alice@example.com", 3600)
    async with get_db_session() as db:
        active = await svc.resolve_commenter(db, conn, "4242")
    assert active.linked and active.principal.email == "alice@example.com"


async def test_offboarding_deletes_every_link_of_the_address(app):
    await _seed()
    await _declare(_person())
    await _declare(_person(email="bob@example.com"), user_id=77, username="bob")

    async with get_db_session() as db:
        assert await svc.delete_all_for_email(db, "alice@example.com") == 1
        await db.commit()

    async with get_db_session() as db:
        rows = (await db.execute(select(VCSIdentityLink))).scalars().all()
    assert [r.terrapod_email for r in rows] == ["bob@example.com"]
