"""保存多形态特典的人工分配队列。"""
from alembic import op
import sqlalchemy as sa

revision = "20261119_0009_edition_bonus_review"
down_revision = "20261119_0008_canonical_link_lang_text"
branch_labels = None
depends_on = None


def upgrade():
    op.execute(sa.text("ALTER TABLE dlsite_bonus_probe_dates ADD COLUMN IF NOT EXISTS edition_assignment JSON"))


def downgrade():
    op.drop_column("dlsite_bonus_probe_dates", "edition_assignment")
