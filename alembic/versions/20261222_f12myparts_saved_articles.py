"""Личные списки артикулов для повторного поиска."""

import sqlalchemy as sa

from alembic import op

revision = "f12myparts"
down_revision = "f11cartlimit"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "customer_articles",
        sa.Column(
            "customer_id",
            sa.Integer(),
            sa.ForeignKey("customers.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("favorites", sa.JSON(), nullable=False),
        sa.Column("recent", sa.JSON(), nullable=False),
    )


def downgrade():
    op.drop_table("customer_articles")
