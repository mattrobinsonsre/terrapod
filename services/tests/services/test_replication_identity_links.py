"""Replication of the two identity links (#2746).

What a failover loses here is not a feature, it is WHO MAY ACT -- and it is lost
silently, in the narrowing direction.

A VCS link is what lets a pull-request comment be authorized against the
commenter's live Terrapod capabilities as well as their push access. Without the
row a promoted node finds no link and falls back to push access alone, so the
second layer disappears with nothing to say so --
`require_identity_mapping_for_commands` defaults false precisely so an unlinked
estate still works, which is what makes the loss quiet.

`terrapod override` is the sharp case: it is authorized by Terrapod RBAC ALONE
and always needs a linked account, so on a promoted node it stops working
outright. The one command a security reviewer needs, failing in a way that reads
as a problem with their own role.

The Slack link is the same class (#556): a Slack-initiated action resolves roles
through (provider, email) off this row, so losing it resolves a DIFFERENT and
smaller role set rather than denying the action.

Both carry identity and never entitlement -- RBAC is re-checked live on every
action, and `pinned_roles` is a ceiling -- so replicating them grants a promoted
node nothing the leader did not already honour.
"""

import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from terrapod.crypto.types import EncryptedText
from terrapod.db.models import SlackIdentityLink, VCSIdentityLink
from terrapod.services import replication, replication_registry

VCS = replication_registry.VCS_IDENTITY_LINKS
SLACK = replication_registry.SLACK_IDENTITY_LINKS

VCS_ID = uuid.uuid4()
OTHER_VCS_ID = uuid.uuid4()
SLACK_ID = uuid.uuid4()
OTHER_SLACK_ID = uuid.uuid4()


def _rows_db(rows):
    db = AsyncMock()
    result = MagicMock()
    result.scalars.return_value.all.return_value = rows
    db.execute.return_value = result
    return db


def _keys_db(keys):
    db = AsyncMock()
    result = MagicMock()
    result.all.return_value = keys
    db.execute.return_value = result
    return db


def _vcs_link(**over):
    fields = {
        "id": VCS_ID,
        "provider": "github",
        "host": "github.com",
        "vcs_user_id": "4242",
        "vcs_login": "reviewer",
        "terrapod_email": "reviewer@example.com",
        "identity_provider": "oidc",
        "identity_subject": "sub-1",
        "pinned_roles": ["security"],
        "linked_via": "declared",
        "linked_at": datetime.now(UTC),
    }
    fields.update(over)
    return VCSIdentityLink(**fields)


def _slack_link(**over):
    fields = {
        "id": SLACK_ID,
        "slack_team_id": "T1",
        "slack_user_id": "U1",
        "terrapod_email": "reviewer@example.com",
        "linked_via": "oauth",
        "linked_at": datetime.now(UTC),
    }
    fields.update(over)
    return SlackIdentityLink(**fields)


class TestNeitherLinkCarriesASecret:
    """So the conditional `encrypted-columns` row genuinely does not apply.

    Asserted rather than assumed: if either link ever gains an `EncryptedText`
    column, `test_replication_matrix_gate` starts demanding that row and this
    test says why it appeared.
    """

    @pytest.mark.parametrize("spec", [VCS, SLACK], ids=["vcs", "slack"])
    def test_no_encrypted_column(self, spec):
        from sqlalchemy import inspect as sa_inspect

        encrypted = [
            c.key
            for c in sa_inspect(spec.model).column_attrs
            if isinstance(c.expression.type, EncryptedText)
        ]
        assert encrypted == []


class TestRegistrationOrder:
    def test_both_links_follow_users_and_roles(self):
        """They key into `users` by email and into `roles` by name, so a peer
        holding a link and neither resolves nothing."""
        # `registered()` is a dict keyed by class name, in registration order.
        names = list(replication.registered())
        parents = max(names.index("users"), names.index("roles"))
        for name in ("vcs_identity_links", "slack_identity_links"):
            assert names.index(name) > parents, f"{name} precedes users/roles"


class TestVCSIdentityLinks:
    @pytest.mark.replication_matrix("vcs_identity_links", "backfill-from-empty")
    async def test_backfill_carries_the_link(self):
        db = _rows_db([_vcs_link()])

        page = await replication.read_backfill(db, VCS)

        assert page[0]["vcs_login"] == "reviewer"
        assert page[0]["terrapod_email"] == "reviewer@example.com"
        # The ceiling travels with the link, or the peer resolves an UNCAPPED
        # identity -- the one direction that would be a widening.
        assert page[0]["pinned_roles"] == ["security"]

    @pytest.mark.replication_matrix("vcs_identity_links", "delta-apply")
    async def test_a_narrowed_ceiling_reaches_the_peer(self):
        """A `pinned_roles` edit is the whole point of the cap, so a peer holding
        the old list honours a ceiling its owner has already lowered."""
        db = AsyncMock()
        existing = _vcs_link(pinned_roles=["security", "admin"])
        db.scalar.return_value = existing

        await replication.apply_upsert(db, VCS, {"id": str(VCS_ID), "pinned_roles": ["security"]})

        assert existing.pinned_roles == ["security"]

    @pytest.mark.replication_matrix("vcs_identity_links", "idempotent-reapply")
    async def test_reapplying_changes_nothing(self):
        db = AsyncMock()
        existing = _vcs_link()
        db.scalar.return_value = existing
        payload = replication.serialize_row(VCS, existing)

        await replication.apply_upsert(db, VCS, payload)

        assert existing.vcs_login == "reviewer"
        db.add.assert_not_called()

    @pytest.mark.replication_matrix("vcs_identity_links", "delete")
    async def test_delete_applies(self):
        """An unlinked account must STAY unlinked: the link is what lets a VCS
        login act as a Terrapod principal, so a revocation that does not travel
        leaves the peer honouring one its owner has withdrawn."""
        db = AsyncMock()

        await replication.apply_delete(db, VCS, str(VCS_ID))

        db.execute.assert_awaited()

    @pytest.mark.replication_matrix("vcs_identity_links", "backfill-converges-deletion")
    async def test_a_revoked_link_does_not_come_back(self):
        db = _keys_db([(VCS_ID,), (OTHER_VCS_ID,)])

        removed = await replication.reconcile_deletions(db, VCS, {str(VCS_ID)})

        assert removed == [str(OTHER_VCS_ID)]


class TestSlackIdentityLinks:
    @pytest.mark.replication_matrix("slack_identity_links", "backfill-from-empty")
    async def test_backfill_carries_the_link(self):
        db = _rows_db([_slack_link()])

        page = await replication.read_backfill(db, SLACK)

        assert page[0]["slack_user_id"] == "U1"
        assert page[0]["terrapod_email"] == "reviewer@example.com"

    @pytest.mark.replication_matrix("slack_identity_links", "delta-apply")
    async def test_a_rebound_principal_reaches_the_peer(self):
        """The bound email decides which roles a Slack action resolves, so a peer
        holding the old one acts as a DIFFERENT principal."""
        db = AsyncMock()
        existing = _slack_link()
        db.scalar.return_value = existing

        await replication.apply_upsert(
            db, SLACK, {"id": str(SLACK_ID), "terrapod_email": "someone@example.com"}
        )

        assert existing.terrapod_email == "someone@example.com"

    @pytest.mark.replication_matrix("slack_identity_links", "idempotent-reapply")
    async def test_reapplying_changes_nothing(self):
        db = AsyncMock()
        existing = _slack_link()
        db.scalar.return_value = existing
        payload = replication.serialize_row(SLACK, existing)

        await replication.apply_upsert(db, SLACK, payload)

        assert existing.terrapod_email == "reviewer@example.com"
        db.add.assert_not_called()

    @pytest.mark.replication_matrix("slack_identity_links", "delete")
    async def test_delete_applies(self):
        db = AsyncMock()

        await replication.apply_delete(db, SLACK, str(SLACK_ID))

        db.execute.assert_awaited()

    @pytest.mark.replication_matrix("slack_identity_links", "backfill-converges-deletion")
    async def test_a_revoked_link_does_not_come_back(self):
        db = _keys_db([(SLACK_ID,), (OTHER_SLACK_ID,)])

        removed = await replication.reconcile_deletions(db, SLACK, {str(SLACK_ID)})

        assert removed == [str(OTHER_SLACK_ID)]
