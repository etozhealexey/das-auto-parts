"""Согласие на один чек при оформлении заказа или перед первой оплатой."""

import sqlalchemy as sa

from alembic import op

revision = "f05c03order1"
down_revision = "f04c03rcpt01"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("orders", sa.Column("receipt_consent_version", sa.String(32)))
    op.add_column("orders", sa.Column("receipt_consent_text", sa.Text()))
    op.add_column("orders", sa.Column("receipt_consented_at", sa.DateTime(timezone=True)))


def downgrade():
    connection = op.get_bind()
    if connection.dialect.name == "postgresql":
        op.execute("LOCK TABLE orders IN ACCESS EXCLUSIVE MODE")
    else:
        op.execute("UPDATE orders SET total = total WHERE 1 = 0")
    if connection.scalar(sa.text(
        "SELECT EXISTS (SELECT 1 FROM orders "
        "WHERE receipt_consent_version IS NOT NULL OR receipt_consent_text IS NOT NULL "
        "OR receipt_consented_at IS NOT NULL)"
    )):
        raise RuntimeError("Заказы содержат согласия покупателей. Сохраните текущую схему.")
    op.drop_column("orders", "receipt_consented_at")
    op.drop_column("orders", "receipt_consent_text")
    op.drop_column("orders", "receipt_consent_version")
