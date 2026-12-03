"""Банковские попытки обычных заказов и системные кассовые проводки."""

import sqlalchemy as sa

from alembic import op

revision = "f03c30live01"
down_revision = "f02b30tg0101"
branch_labels = None
depends_on = None


def system_actors(nullable):
    for table, column in (("payments", "manager_id"), ("crm_cash_entries", "actor_id")):
        with op.batch_alter_table(table) as batch:
            batch.alter_column(column, existing_type=sa.Integer(), nullable=nullable)


def upgrade():
    system_actors(True)
    op.create_table(
        "tbank_live_attempts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("order_id", sa.Integer(), sa.ForeignKey("orders.id"), nullable=False),
        sa.Column("bank_order_id", sa.String(32), nullable=False, unique=True),
        sa.Column("terminal_digest", sa.String(64), nullable=False),
        sa.Column("init_not_created", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("amount", sa.BigInteger(), nullable=False),
        sa.Column("payment_id", sa.String(20)),
        sa.Column("status", sa.String(24)),
        sa.Column("payment_url", sa.Text()),
        sa.Column("receipt_method", sa.String(20)),
        sa.Column("booked_payment_id", sa.Integer(), sa.ForeignKey("payments.id"), unique=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint("terminal_digest", "payment_id", name="uq_tbank_live_terminal_payment"),
        sa.CheckConstraint("amount > 0", name="ck_tbank_live_amount"),
    )
    op.create_index("ix_tbank_live_attempts_order_id", "tbank_live_attempts", ["order_id"])


def downgrade():
    connection = op.get_bind()
    if connection.dialect.name == "postgresql":
        op.execute(
            "LOCK TABLE tbank_live_attempts, payments, crm_cash_entries IN ACCESS EXCLUSIVE MODE"
        )
    else:
        op.execute("UPDATE tbank_live_attempts SET amount = amount WHERE 1 = 0")
    if connection.scalar(sa.text("SELECT EXISTS (SELECT 1 FROM tbank_live_attempts)")):
        raise RuntimeError(
            "Сохранены попытки реальной оплаты. Для отката восстановите резервную копию."
        )
    op.drop_table("tbank_live_attempts")
    system_actors(False)
