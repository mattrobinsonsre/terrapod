"""the run spine for a Helm compare/deploy pair: the capability, the shape, the clocks (#2939)

Seven columns across three tables, nothing dropped or retyped. Expand-only in
the strongest sense: a replica running the previous release neither reads nor
writes any of them, so a rolling upgrade is unaffected in both directions.

**The phase PAIR is one capability, not two** (#2719). A compare with no deploy
is a diff nobody can act on, and a deploy with no compare is the unreviewed
convergence that issue exists to refuse -- so `helm_enabled` declares both, the
way `plan_apply_enabled` declares a pair.

**`runs.phase_sequence` is the one genuinely new idea here**, and it exists
because no set of booleans can replace it. The claim loop discriminates on RUN
columns rather than on the workspace's -- deliberately, because a run's shape
must not be rewritten by somebody editing the workspace mid-flight -- and with
five phases `is_configure=false` plus a Helm-enabled workspace is ambiguous
between `(plan, apply, compare, deploy)` and `(compare, deploy)`. A fourth
boolean would resolve that one case and the capability after this would need a
fifth. The ordered list is the honest representation, and it is what
`_claim_predecessor` already reasons over.

**It is NULLABLE and deliberately NOT backfilled.** NULL means "created before
this column existed", which the claim reads as the pre-#2939 shape and
discriminates with exactly the predicates it used before. Two reasons not to
backfill:

  - a rolling upgrade has OLD replicas still creating runs, and they will never
    set it. Backfilling existing rows would leave that hole open anyway, so the
    NULL branch has to exist regardless -- at which point the backfill buys
    nothing and costs a data step over every historic run.
  - an old replica could not have created a Helm run in any case, so NULL ->
    "plan/apply, plus a configure if the flags say so" is not a guess. It is
    exactly what that replica meant.

That NULL branch is the contraction to drop once every supported line writes the
column -- 3.0 at the earliest, per the expand/contract rule -- and it is what
stops an in-flight run stalling mid-rollout until then.

**Four timestamps rather than two**, matching the plan/apply/configure pairs for
the two reasons `configure_started_at` records. `_phase_start_of` measures a
phase's stale clock from when THAT phase began, so a deploy waiting on a
rollout must not be judged against its apply's age; and `_apply_status` must be
able to tell "the apply failed" from "the apply succeeded and the deploy
failed", which are the same `errored` status with the same two apply timestamps
set.

**Defaults keep every existing row exactly as it is.** Both booleans are FALSE
and every timestamp NULL, so no data step is needed and nothing reads them on a
row that predates the column. A deployment that never enables Helm carries the
seven columns and never sets them, which is how "those users pay nothing"
stays true rather than being asserted.

Revision ID: f89c4cb97e87
Revises: 5fd690b533b8
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "f89c4cb97e87"
down_revision: str | None = "5fd690b533b8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # One more operation a workspace can HAVE, beside `plan_apply_enabled` and
    # `configure_enabled`. FALSE so every existing workspace's phase sequence
    # is byte-identical and the Helm pair is opt-in.
    op.add_column(
        "workspaces",
        sa.Column("helm_enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    # The same column on the rule, for the reason #1929 added `configure_enabled`
    # there: a rule that cannot declare the operation materialises workspaces
    # that silently cannot deploy, and a fleet of them would have to be edited
    # one at a time.
    op.add_column(
        "autodiscovery_rules",
        sa.Column("helm_enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    # NULLABLE and not backfilled -- see the module docstring. The claim reads
    # NULL as the pre-#2939 shape.
    op.add_column("runs", sa.Column("phase_sequence", JSONB(), nullable=True))
    for column in (
        "compare_started_at",
        "compare_finished_at",
        "deploy_started_at",
        "deploy_finished_at",
    ):
        op.add_column("runs", sa.Column(column, sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    for column in (
        "deploy_finished_at",
        "deploy_started_at",
        "compare_finished_at",
        "compare_started_at",
        "phase_sequence",
    ):
        op.drop_column("runs", column)
    op.drop_column("autodiscovery_rules", "helm_enabled")
    op.drop_column("workspaces", "helm_enabled")
