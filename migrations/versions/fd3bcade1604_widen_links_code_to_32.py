"""widen_links_code_to_32

Revision ID: fd3bcade1604
Revises: 36e202db7661
Create Date: 2026-11-10 13:37:09.879171

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "fd3bcade1604"
down_revision: str | Sequence[str] | None = "36e202db7661"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.alter_column(
        "links",
        "code",
        existing_type=sa.String(length=7),
        type_=sa.String(length=32),
        existing_nullable=False,
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.alter_column(
        "links",
        "code",
        existing_type=sa.String(length=32),
        type_=sa.String(length=7),
        existing_nullable=False,
    )
