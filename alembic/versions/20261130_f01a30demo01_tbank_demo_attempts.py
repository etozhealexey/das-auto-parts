"""Заказы и попытки тестовой оплаты через Т-Банк."""

import sqlalchemy as sa

from alembic import op

revision = "f01a30demo01"
down_revision = "e3c627auth03"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "orders", sa.Column("tbank_demo", sa.Boolean(), server_default=sa.false(), nullable=False)
    )
    op.create_table(
        "tbank_demo_attempts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "order_id", sa.Integer(), sa.ForeignKey("orders.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("bank_order_id", sa.String(32), nullable=False, unique=True),
        sa.Column("terminal_digest", sa.String(64), nullable=False),
        sa.Column("init_not_created", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("amount", sa.BigInteger(), nullable=False),
        sa.Column("payment_id", sa.String(20)),
        sa.Column("status", sa.String(24)),
        sa.Column("payment_url", sa.Text()),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint("terminal_digest", "payment_id", name="uq_tbank_demo_terminal_payment"),
        sa.CheckConstraint("amount > 0", name="ck_tbank_demo_amount"),
    )
    op.create_index("ix_tbank_demo_attempts_order_id", "tbank_demo_attempts", ["order_id"])


def downgrade():
    # Берём блокировку до проверки, иначе конкурентный checkout успеет создать DEMO-заказ.
    connection = op.get_bind()
    has_demo = "EXISTS (SELECT 1 FROM orders WHERE tbank_demo) OR EXISTS (SELECT 1 FROM tbank_demo_attempts)"
    message = "Есть тестовые заказы Т-Банка. Для отката восстановите резервную копию тестовой БД."
    if connection.dialect.name == "postgresql":
        op.execute("LOCK TABLE orders, tbank_demo_attempts IN ACCESS EXCLUSIVE MODE")
        op.execute(f"DO $$ BEGIN IF {has_demo} THEN RAISE EXCEPTION '{message}'; END IF; END $$")
    else:
        op.execute("UPDATE orders SET tbank_demo = tbank_demo WHERE 1 = 0")
        if connection.scalar(sa.text("SELECT " + has_demo)):
            raise RuntimeError(message)
    op.drop_table("tbank_demo_attempts")
    op.drop_column("orders", "tbank_demo")
