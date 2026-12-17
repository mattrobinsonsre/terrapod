"""Replication of inbound OIDC trust policies (#2782).

The grant half of federation, replicated for the same reason the role assignments are:
a promoted follower that does not honour the same policies refuses every CI exchange at
exactly the moment a failover has already made things worse.

Only the GRANT travels. The trusted-issuer list is Helm config and reaches a follower
through its own chart, so a policy naming an issuer that node has not been given refuses
there — correctly, because that is the operator's declaration rather than ours to carry.
"""

import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest

from terrapod.db.models import OIDCTrustPolicy
from terrapod.services import replication, replication_registry

POLICIES = replication_registry.OIDC_TRUST_POLICIES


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


def _policy(**kw):
    kw.setdefault("id", uuid.uuid4())
    kw.setdefault("name", "gh-publish")
    kw.setdefault("issuer", "github-actions")
    kw.setdefault("conditions", {"repository_id": "123"})
    kw.setdefault("pinned_roles", ["registry-publisher"])
    return OIDCTrustPolicy(**kw)


class TestOIDCTrustPolicies:
    @pytest.mark.replication_matrix("oidc_trust_policies", "backfill-from-empty")
    async def test_backfill_carries_the_conditions_and_the_pin(self):
        """Both are the grant. A row arriving without its conditions would match
        nothing; one arriving without its pin would mint a token with no ceiling."""
        db = _rows_db([_policy()])

        page = await replication.read_backfill(db, POLICIES)

        assert page[0]["conditions"] == {"repository_id": "123"}
        assert page[0]["pinned_roles"] == ["registry-publisher"]
        assert page[0]["issuer"] == "github-actions"

    @pytest.mark.replication_matrix("oidc_trust_policies", "delta-apply")
    async def test_a_new_policy_inserts(self):
        db = AsyncMock()
        db.scalar.return_value = None
        pid = uuid.uuid4()

        await replication.apply_upsert(
            db,
            POLICIES,
            {
                "id": str(pid),
                "name": "gh-publish",
                "issuer": "github-actions",
                "conditions": {"repository_id": "123"},
                "pinned_roles": ["registry-publisher"],
            },
        )

        db.add.assert_called_once()
        added = db.add.call_args.args[0]
        assert added.name == "gh-publish"
        assert added.conditions == {"repository_id": "123"}

    @pytest.mark.replication_matrix("oidc_trust_policies", "delta-apply")
    async def test_narrowing_a_policy_propagates(self):
        """A tightened condition set must reach the follower. If it did not, the
        follower would keep honouring the WIDER policy the leader just replaced —
        a withdrawal of trust that silently did not happen."""
        db = AsyncMock()
        existing = _policy(conditions={"repository_id": "123"})
        db.scalar.return_value = existing
        payload = replication.serialize_row(POLICIES, existing)
        payload["conditions"] = {"repository_id": "123", "ref": "refs/heads/main"}

        await replication.apply_upsert(db, POLICIES, payload)

        assert existing.conditions == {"repository_id": "123", "ref": "refs/heads/main"}

    @pytest.mark.replication_matrix("oidc_trust_policies", "idempotent-reapply")
    async def test_reapplying_changes_nothing(self):
        db = AsyncMock()
        existing = _policy()
        db.scalar.return_value = existing
        payload = replication.serialize_row(POLICIES, existing)

        await replication.apply_upsert(db, POLICIES, payload)
        await replication.apply_upsert(db, POLICIES, payload)

        assert existing.conditions == {"repository_id": "123"}
        assert existing.pinned_roles == ["registry-publisher"]

    @pytest.mark.replication_matrix("oidc_trust_policies", "delete")
    async def test_a_revoked_policy_is_deleted_on_the_follower(self):
        """Revocation is the urgent path here, exactly as it is for api_tokens: a
        policy removed on the leader must not keep minting tokens on the follower."""
        db = AsyncMock()
        entity_id = replication.encode_entity_id(POLICIES, [str(uuid.uuid4())])

        await replication.apply_delete(db, POLICIES, entity_id)

        db.execute.assert_awaited()

    @pytest.mark.replication_matrix("oidc_trust_policies", "backfill-converges-deletion")
    async def test_a_deleted_policy_does_not_survive_a_backfill(self):
        """The api_tokens lesson: a hard delete converges only because the delta path
        records it AND backfill reconciles. Without both, a revoked trust policy comes
        back to life at a failover, after the revocation was performed and confirmed."""
        kept, gone = str(uuid.uuid4()), str(uuid.uuid4())
        db = _keys_db([(kept,), (gone,)])

        removed = await replication.reconcile_deletions(db, POLICIES, {kept})

        assert removed == [gone]
