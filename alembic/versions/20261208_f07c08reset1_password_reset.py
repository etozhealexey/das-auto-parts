"""Одноразовая ссылка восстановления для существующих учётных записей."""

import sqlalchemy as sa

from alembic import op

revision = "f07c08reset1"
down_revision = "f06c07cost01"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("customers", sa.Column("reset_token_hash", sa.String(64), nullable=True))
    op.add_column("customers", sa.Column("reset_requested_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index("ix_customers_reset_token_hash", "customers", ["reset_token_hash"], unique=True)


def downgrade():
    op.drop_index("ix_customers_reset_token_hash", table_name="customers")
    op.drop_column("customers", "reset_requested_at")
    op.drop_column("customers", "reset_token_hash")
