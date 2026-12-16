"""pr_sessions.auto_merge_outcome / auto_merge_reason: expand-only; the downgrade drops them

Records the last auto-merge outcome and reason on a PR session so the edit-in-place
PR status comment can show why auto-merge did not merge (e.g. a provider 403/405
rejection, provider exception, or unmet workspace gate) instead of leaving the cause
only in API logs (#2760).

Expand-only and safe under a rolling upgrade: both columns are nullable with no
backfill needed. Older replicas ignore them while writing existing columns, and
rows without a recorded outcome render identically to before.

Revision ID: 7b8e9a4c2d1f
Revises: 56fcfc61d36d
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "7b8e9a4c2d1f"
down_revision: str | None = "56fcfc61d36d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "pr_sessions",
        sa.Column("auto_merge_outcome", sa.String(32), nullable=True),
    )
    op.add_column(
        "pr_sessions",
        sa.Column("auto_merge_reason", sa.Text(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("pr_sessions", "auto_merge_reason")
    op.drop_column("pr_sessions", "auto_merge_outcome")
