"""Deployment-wide Slack defaults: per-workspace triggers and an off switch

Three columns on each of `workspaces` and `autodiscovery_rules`, all additive:

* `slack_triggers` (nullable) -- which run events reach the channel (#2865).
  NULL inherits `slack.default_triggers`; an empty list posts nothing.
* `slack_enabled` (default TRUE) -- the per-workspace off switch (#2885).

No backfill and no data migration, and that is the point: `slack_channel`
changes MEANING rather than value. Empty used to mean "this workspace posts
nothing" and now means "inherit `slack.default_channel`", which are the same
thing for every existing deployment because none has a default set yet -- the
value is absent by default and nothing reads it until an operator sets one. So
every row keeps the behaviour it has today, and an operator opts in by setting
the default rather than by this migration doing something to their data.

`slack_enabled` defaults TRUE for the same reason: a workspace that was silent
because its channel was empty stays silent (no channel, no default, nothing to
post to), and one that named a channel keeps posting to it.

Expand-only -- nothing is dropped, renamed or retyped -- so no
`schema_contractions` row. See #2885, #2865.

Revision ID: 5fd690b533b8
Revises: b90bd1afa281
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "5fd690b533b8"
down_revision = "b90bd1afa281"
branch_labels = None
depends_on = None

_TABLES = ("workspaces", "autodiscovery_rules")


def upgrade() -> None:
    for table in _TABLES:
        op.add_column(
            table,
            sa.Column("slack_triggers", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        )
        op.add_column(
            table,
            sa.Column(
                "slack_enabled",
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("true"),
            ),
        )


def downgrade() -> None:
    for table in _TABLES:
        op.drop_column(table, "slack_enabled")
        op.drop_column(table, "slack_triggers")
