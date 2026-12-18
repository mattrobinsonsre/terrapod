"""Rename oidc_trust_policies to oidc_grants, and pinned_roles to roles

The object is a GRANT, not a policy. AWS and Vault agree with each other that a *role* is
the assumable thing and a *policy* is the permission unit; Terrapod's `Role` plays the
part both of them call a policy, so `oidc_trust_policies` inverted the relationship a
reader arriving from either product already holds. See #2782.

`pinned_roles` -> `roles` for the same reason in miniature: the column was borrowed from
#495, where a pin genuinely NARROWS a bound service token to a subset of its owner's roles.
An exchanged token is detached -- no owner, no subset -- so nothing is being pinned and the
word described a mechanism that is not happening.

A RENAME rather than an edit to `747f11a46639`, which created the table. That revision is
in no release (absent from v2.0.0 and release/v2.0, checked against a control that is
present), so editing it would have been tempting -- but a database tracking `main` has
already applied it, and alembic would mark an edited revision done without running the
change. A rename is correct whatever state a database is in.

No expand/contract, and this is the one place that needs saying: the table and both its
indexes are unreleased, so no deployment reads them and nothing can be mid-upgrade against
them. `api_tokens.pinned_roles` is a DIFFERENT column, shipped since #495, and its rename
is a separate expand/contract arc that this migration deliberately does not touch.

Revision ID: 629ba079b8de
Revises: 747f11a46639
"""

from alembic import op

revision = "629ba079b8de"
down_revision = "747f11a46639"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.rename_table("oidc_trust_policies", "oidc_grants")
    op.alter_column("oidc_grants", "pinned_roles", new_column_name="roles")
    # The constraint and index carry the old table's name, and a name that no longer
    # describes its table is how the next person looking for them fails to find them.
    op.execute(
        "ALTER TABLE oidc_grants RENAME CONSTRAINT uq_oidc_trust_policies_name TO uq_oidc_grants_name"
    )
    op.execute("ALTER INDEX ix_oidc_trust_policies_issuer RENAME TO ix_oidc_grants_issuer")


def downgrade() -> None:
    op.execute("ALTER INDEX ix_oidc_grants_issuer RENAME TO ix_oidc_trust_policies_issuer")
    op.execute(
        "ALTER TABLE oidc_grants RENAME CONSTRAINT uq_oidc_grants_name TO uq_oidc_trust_policies_name"
    )
    op.alter_column("oidc_grants", "roles", new_column_name="pinned_roles")
    op.rename_table("oidc_grants", "oidc_trust_policies")
