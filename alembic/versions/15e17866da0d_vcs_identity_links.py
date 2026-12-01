"""vcs identity links: expand-only new table; the downgrade drops it

Revision ID: 15e17866da0d
Revises: 80499ff0ef90
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

from alembic import op

revision: str = "15e17866da0d"
down_revision: str | None = "80499ff0ef90"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "vcs_identity_links",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("provider", sa.String(length=20), nullable=False),
        sa.Column("host", sa.String(length=255), nullable=False),
        sa.Column("vcs_user_id", sa.String(length=64), nullable=False),
        sa.Column("vcs_login", sa.String(length=255), nullable=False),
        sa.Column("terrapod_email", sa.String(length=320), nullable=False),
        sa.Column("identity_provider", sa.String(length=63), nullable=False),
        sa.Column("identity_subject", sa.String(length=255), nullable=True),
        sa.Column("pinned_roles", JSONB(), nullable=False),
        sa.Column("linked_via", sa.String(length=32), nullable=False),
        sa.Column("linked_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("provider", "host", "vcs_user_id", name="uq_vcs_identity"),
        sa.CheckConstraint(
            "CASE WHEN jsonb_typeof(pinned_roles) = 'array' "
            "THEN jsonb_array_length(pinned_roles) > 0 ELSE false END",
            name="ck_vcs_identity_links_pinned_roles",
        ),
    )
    op.create_index(
        "ix_vcs_identity_links_owner",
        "vcs_identity_links",
        ["terrapod_email", "identity_provider"],
    )


def downgrade() -> None:
    op.drop_index("ix_vcs_identity_links_owner", table_name="vcs_identity_links")
    op.drop_table("vcs_identity_links")
