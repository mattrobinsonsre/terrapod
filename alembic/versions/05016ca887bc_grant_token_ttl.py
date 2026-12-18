"""Per-grant token duration, in seconds, and a seconds-granular token lifespan

Three tiers, which is what both prior arts have and what a single value could not express:

  platform maximum   auth.service_token_max_ttl_hours   (existing config, unchanged)
  grant maximum      oidc_grants.token_max_ttl_seconds  (NULL inherits the platform's)
  grant default      oidc_grants.token_ttl_seconds      (NULL means one hour)
  requested          duration-seconds on the exchange   (absent takes the grant default)

Vault's JWT auth role carries the middle two as `token_ttl` and `token_max_ttl`; AWS has
`MaxSessionDuration` on the role and `DurationSeconds` on the request. A grant can only
ever narrow: each tier is clamped by the one above it.

SECONDS, and `api_tokens.lifespan_seconds` is why that is honest rather than decorative.
`lifespan_hours` is an integer column in hours, so until now NOTHING this platform mints
could express a sub-hour lifetime -- an hour was the floor for every token, which is against
the whole short-lived-credential argument. A seconds column on the grant without this one
would have promised a granularity the credential does not have and rounded it away.

ADDITIVE, and deliberately not a contraction: `lifespan_hours` stays, every existing row
has `lifespan_seconds` NULL, and `token_expires_at` prefers seconds only when set. So a
token written before this revision expires at exactly the moment it did before. Replacing
`lifespan_hours` is a later, separate arc that needs a deprecation window; see #2890, which
is about that function's cap not binding at all.

Revision ID: 05016ca887bc
Revises: 629ba079b8de
"""

import sqlalchemy as sa
from alembic import op

revision = "05016ca887bc"
down_revision = "629ba079b8de"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("oidc_grants", sa.Column("token_ttl_seconds", sa.Integer(), nullable=True))
    op.add_column("oidc_grants", sa.Column("token_max_ttl_seconds", sa.Integer(), nullable=True))
    op.add_column("api_tokens", sa.Column("lifespan_seconds", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("api_tokens", "lifespan_seconds")
    op.drop_column("oidc_grants", "token_max_ttl_seconds")
    op.drop_column("oidc_grants", "token_ttl_seconds")
