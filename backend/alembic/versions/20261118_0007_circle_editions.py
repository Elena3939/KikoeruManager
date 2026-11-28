"""保存社团发行形态和特典证据。"""
from alembic import op


revision = "20261118_0007_circle_editions"
down_revision = "20261111_0006_activity_ops"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("ALTER TABLE circle_works ADD COLUMN IF NOT EXISTS edition_facts JSONB")
    op.execute("ALTER TABLE circle_completion_heads ADD COLUMN IF NOT EXISTS previous_snapshot JSONB")


def downgrade():
    op.drop_column("circle_completion_heads", "previous_snapshot")
    op.drop_column("circle_works", "edition_facts")
