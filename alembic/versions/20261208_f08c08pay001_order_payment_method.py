"""Способ оплаты, выбранный покупателем при оформлении заказа."""

import sqlalchemy as sa

from alembic import op

revision = "f08c08pay001"
down_revision = "f06c07cost01"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "orders",
        sa.Column(
            "payment_method",
            sa.String(20),
            sa.CheckConstraint(
                "payment_method IN ('online_card', 'cash_on_delivery')",
                name="ck_orders_payment_method",
            ),
            nullable=True,
        ),
    )


def downgrade():
    connection = op.get_bind()
    has_method = "EXISTS (SELECT 1 FROM orders WHERE payment_method IS NOT NULL)"
    message = "В заказах сохранён выбор способа оплаты. Сохраните текущую схему."
    if connection.dialect.name == "postgresql":
        op.execute("LOCK TABLE orders IN ACCESS EXCLUSIVE MODE")
        op.execute(f"DO $$ BEGIN IF {has_method} THEN RAISE EXCEPTION '{message}'; END IF; END $$")
    else:
        op.execute("UPDATE orders SET total = total WHERE 1 = 0")
        if connection.scalar(sa.text("SELECT " + has_method)):
            raise RuntimeError(message)
    op.drop_column("orders", "payment_method")
