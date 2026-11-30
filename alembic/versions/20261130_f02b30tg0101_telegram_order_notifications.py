"""Очередь уведомлений менеджеров для новых заказов с сайта."""

import sqlalchemy as sa

from alembic import op

revision = "f02b30tg0101"
down_revision = "f01a30demo01"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "telegram_order_notifications",
        sa.Column(
            "order_id",
            sa.Integer(),
            sa.ForeignKey("orders.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("number", sa.String(30), nullable=False),
        sa.Column("total", sa.Numeric(12, 2), nullable=False),
        sa.Column("quantity", sa.Integer(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("sent_at", sa.DateTime(timezone=True)),
    )
    op.create_index(
        "ix_telegram_order_notifications_due",
        "telegram_order_notifications",
        ["next_attempt_at", "order_id"],
        postgresql_where=sa.text("next_attempt_at IS NOT NULL"),
        sqlite_where=sa.text("next_attempt_at IS NOT NULL"),
    )


def downgrade():
    connection = op.get_bind()
    pending = "EXISTS (SELECT 1 FROM telegram_order_notifications WHERE sent_at IS NULL)"
    message = "Есть неотправленные уведомления Telegram. Дождитесь доставки перед откатом БД."
    if connection.dialect.name == "postgresql":
        op.execute("LOCK TABLE telegram_order_notifications IN ACCESS EXCLUSIVE MODE")
        op.execute(f"DO $$ BEGIN IF {pending} THEN RAISE EXCEPTION '{message}'; END IF; END $$")
    else:
        op.execute("UPDATE telegram_order_notifications SET attempts = attempts WHERE 1 = 0")
        if connection.scalar(sa.text("SELECT " + pending)):
            raise RuntimeError(message)
    op.drop_table("telegram_order_notifications")
