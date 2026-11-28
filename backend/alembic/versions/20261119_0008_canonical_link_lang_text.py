"""允许保存 DLsite 复合语言证据。"""
from alembic import op
import sqlalchemy as sa


revision = "20261119_0008_canonical_link_lang_text"
down_revision = "20261118_0007_circle_editions"
branch_labels = None
depends_on = None


def upgrade():
    op.alter_column(
        "work_canonical_links",
        "lang",
        existing_type=sa.String(length=20),
        type_=sa.Text(),
        existing_nullable=True,
    )


def downgrade():
    op.alter_column(
        "work_canonical_links",
        "lang",
        existing_type=sa.Text(),
        type_=sa.String(length=20),
        existing_nullable=True,
    )
