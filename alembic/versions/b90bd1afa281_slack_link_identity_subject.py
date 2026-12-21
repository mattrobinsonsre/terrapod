"""Record the IdP subject on a Slack identity link

A role granted by a `claims_to_roles` rule or an IdP group reaches API tokens as
of #2913, keyed on `(provider, subject)` -- the identity, because keying role
state on an address is GHSA-3m8x-ff8g-7x8c. `SlackIdentityLink` carried the
provider and not the subject, so `slack_interactions` resolved roles without one
and got no derived roles at all: a claims-granted admin had an admin console and
admin API tokens and was still refused on the `terrapod apply` flow. See #2919.

Expand-only and nullable, which is also the degrade: a link made before this
column resolves exactly as it does today -- from the assignment tables alone --
until its owner re-links. That mirrors how `identity_provider` was added to this
same table, where a NULL means "we do not know" and the answer is to grant
nothing rather than to guess.

Nothing is contracted, so there is no `schema_contractions` row: every column
stays present and readable, and a replica that predates this one sends a payload
without the key, which the receiver skips. A pod running older code simply does
not select it.

Revision ID: b90bd1afa281
Revises: 05016ca887bc
"""

import sqlalchemy as sa
from alembic import op

revision = "b90bd1afa281"
down_revision = "05016ca887bc"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "slack_identity_links",
        sa.Column("identity_subject", sa.String(255), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("slack_identity_links", "identity_subject")
