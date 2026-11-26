"""Отзываемые сессии сайта и CRM."""

import sqlalchemy as sa

from alembic import op

revision = "e3c627auth03"
down_revision = "e2b627crm002"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "customer_sessions",
        sa.Column("token_hash", sa.String(64), primary_key=True),
        sa.Column("customer_id", sa.Integer(), sa.ForeignKey("customers.id", ondelete="CASCADE"), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_customer_sessions_expires_at", "customer_sessions", ["expires_at"])


def downgrade():
    op.drop_table("customer_sessions")
