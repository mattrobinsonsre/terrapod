"""api_tokens.sso_roles: the IdP-derived roles a terraform login token was minted with

`terraform login` resolves the caller's roles from three sources at the SSO callback:
IdP groups, `claims_to_roles`, and stored assignments. A session keeps all three. The
API token minted from the same login kept none of the first two, because role
resolution for a token reads the assignment tables only and the IdP's claims are gone
by then. So a user granted `admin` by a `claims_to_roles` rule was admin in the browser
and `everyone` on the CLI.

ADDITIVE: every existing row is NULL, which resolves exactly as before.

Revision ID: 3f6d2a9c1b7e
Revises: 05016ca887bc
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "3f6d2a9c1b7e"
down_revision = "05016ca887bc"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("api_tokens", sa.Column("sso_roles", JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("api_tokens", "sso_roles")
