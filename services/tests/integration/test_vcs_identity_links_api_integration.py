"""The identity-link route on real Postgres: a link and its audit row commit together."""

from unittest.mock import patch

import pytest
from sqlalchemy import select

from terrapod.db.models import AuditLog, VCSIdentityLink
from terrapod.db.session import get_db_session
from tests.integration.test_vcs_identity_service_integration import (
    _HOST,
    _gitlab_says,
    _person,
    _seed,
)

pytestmark = pytest.mark.integration


async def test_a_link_and_its_audit_row_commit_together(app, client):
    """Through the route on real Postgres: an audit row that cannot be written
    takes the link down with it, and a good one lands beside it."""
    from terrapod.db.models import generate_uuid7
    from tests.integration.conftest import AUTH, set_auth

    await _seed()
    set_auth(app, _person())
    body = {
        "data": {
            "type": "vcs-identity-links",
            "attributes": {
                "provider": "gitlab",
                "host": _HOST,
                "vcs-login": "alice",
                "pinned-roles": ["developers"],
            },
        }
    }

    def _broken(db, _entries):
        db.add(AuditLog(id=generate_uuid7(), action="vcs_identity.link.create", status_code=None))
        return 1

    with (
        _gitlab_says(4242, "alice"),
        patch("terrapod.api.routers.vcs_identity_links.add_audit_events", side_effect=_broken),
    ):
        r = await client.post("/api/v1/vcs-identity-links", json=body, headers=AUTH)
    assert r.status_code == 500, r.text
    async with get_db_session() as db:
        assert (await db.execute(select(VCSIdentityLink))).scalars().all() == []

    with _gitlab_says(4242, "alice"):
        r = await client.post("/api/v1/vcs-identity-links", json=body, headers=AUTH)
    assert r.status_code == 201, r.text
    async with get_db_session() as db:
        links = (await db.execute(select(VCSIdentityLink))).scalars().all()
        audits = (
            (
                await db.execute(
                    select(AuditLog).where(AuditLog.action == "vcs_identity.link.create")
                )
            )
            .scalars()
            .all()
        )
    assert [link.vcs_user_id for link in links] == ["4242"]
    assert [a.resource_id for a in audits] == [r.json()["data"]["id"]]


async def test_an_unwritable_audit_row_is_a_fixed_500_not_a_conflict(app, client):
    """The app-wide handler turns any commit-time integrity error into a 409, which
    here would read as "already linked"; the route answers a 500 of its own."""
    from terrapod.db.models import generate_uuid7
    from tests.integration.conftest import AUTH, set_auth

    await _seed()
    set_auth(app, _person())
    body = {
        "data": {
            "type": "vcs-identity-links",
            "attributes": {
                "provider": "gitlab",
                "host": _HOST,
                "vcs-login": "alice",
                "pinned-roles": ["developers"],
            },
        }
    }

    def _broken(db, _entries):
        db.add(AuditLog(id=generate_uuid7(), action="vcs_identity.link.create", status_code=None))
        return 1

    with (
        _gitlab_says(4242, "alice"),
        patch("terrapod.api.routers.vcs_identity_links.add_audit_events", side_effect=_broken),
    ):
        r = await client.post("/api/v1/vcs-identity-links", json=body, headers=AUTH)

    assert r.status_code == 500, r.text
    assert "already linked" not in r.text
    assert r.json()["errors"][0]["detail"] == "The link could not be recorded; nothing was changed"
    async with get_db_session() as db:
        assert (await db.execute(select(VCSIdentityLink))).scalars().all() == []
