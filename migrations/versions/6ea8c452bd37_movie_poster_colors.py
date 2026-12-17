"""Store original and harmonized movie poster colors."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "6ea8c452bd37"
down_revision = "5c2a9e71f4d0"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("movies", sa.Column("poster_colors", sa.JSON().with_variant(JSONB(), "postgresql"), nullable=True))


def downgrade():
    op.drop_column("movies", "poster_colors")
