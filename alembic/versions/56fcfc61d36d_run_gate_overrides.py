"""runs.gate_overrides: expand-only, defaulted; the downgrade drops it

Who overrode which gate on a run, and why. The reason previously lived only in
the `run.override` audit row's human-readable `detail`, which the pull request
status comment parsed back out — so its wording was a wire contract, and the
attribution expired with `audit.retention_days` (#2744).

Expand-only and safe under a rolling upgrade: the column is added with a
server-side default, so an older replica that knows nothing about it keeps
reading and writing every other column, and a row it inserts gets `{}`. No
backfill — a run overridden before this has no record, and the status comment
already renders the attribution conditionally, exactly as it did past retention.

Revision ID: 56fcfc61d36d
Revises: 15e17866da0d
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "56fcfc61d36d"
down_revision: str | None = "15e17866da0d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "runs",
        sa.Column("gate_overrides", JSONB(), nullable=False, server_default="{}"),
    )


def downgrade() -> None:
    op.drop_column("runs", "gate_overrides")
