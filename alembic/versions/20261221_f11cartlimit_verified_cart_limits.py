"""Ограничения количества из последней перепроверки корзины."""

import sqlalchemy as sa

from alembic import op

revision = "f11cartlimit"
down_revision = "f10costknown"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("cart_items", sa.Column("limits_checked_at", sa.DateTime(timezone=True)))
    op.add_column("cart_items", sa.Column("checked_amount", sa.Integer()))
    op.add_column("cart_items", sa.Column("checked_packing", sa.Integer()))


def downgrade():
    op.drop_column("cart_items", "checked_packing")
    op.drop_column("cart_items", "checked_amount")
    op.drop_column("cart_items", "limits_checked_at")
