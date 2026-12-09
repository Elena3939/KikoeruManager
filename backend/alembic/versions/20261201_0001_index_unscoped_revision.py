"""记录库存索引中没有路径流水的视图变更。"""
from alembic import op
import sqlalchemy as sa

revision = "20261201_0001_index_scope"
down_revision = "20261119_0009_edition_bonus_review"
branch_labels = None
depends_on = None


def upgrade():
    op.execute(sa.text(
        "ALTER TABLE library_index_status "
        "ADD COLUMN IF NOT EXISTS unscoped_view_revision BIGINT NOT NULL DEFAULT 0"
    ))


def downgrade():
    op.drop_column("library_index_status", "unscoped_view_revision")
