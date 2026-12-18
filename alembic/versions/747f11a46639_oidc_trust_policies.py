"""oidc trust policies

Revision ID: 747f11a46639
Revises: 7b8e9a4c2d1f
Create Date: 2026-12-17

The grant half of inbound OIDC federation (#2782). Expand-only: one new table, nothing
altered and nothing dropped, so no `schema_contractions` row is needed -- every column an
older replica reads is still present and readable throughout a rolling upgrade.

Inert on arrival. The exchange endpoint consults these rows, and until an operator both
declares an issuer in Helm and creates a policy, the table is empty and grants nothing.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "747f11a46639"
down_revision = "7b8e9a4c2d1f"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "oidc_trust_policies",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("name", sa.String(64), nullable=False),
        sa.Column("issuer", sa.String(32), nullable=False),
        sa.Column(
            "conditions",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default="{}",
        ),
        sa.Column(
            "pinned_roles",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default="[]",
        ),
        sa.Column("description", sa.Text(), nullable=False, server_default=""),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_by", sa.String(320), nullable=False, server_default=""),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("name", name="uq_oidc_trust_policies_name"),
    )
    op.create_index("ix_oidc_trust_policies_issuer", "oidc_trust_policies", ["issuer"])


def downgrade() -> None:
    op.drop_index("ix_oidc_trust_policies_issuer", table_name="oidc_trust_policies")
    op.drop_table("oidc_trust_policies")
