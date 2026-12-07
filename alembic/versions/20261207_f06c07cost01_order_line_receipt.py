"""Явная связь закупочной цены строки заказ-наряда с приходной накладной."""

import sqlalchemy as sa

from alembic import op

revision = "f06c07cost01"
down_revision = "f05c03order1"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("crm_order_lines") as batch:
        batch.add_column(sa.Column("cost_receipt_movement_id", sa.Integer(), nullable=True))
        batch.create_foreign_key(
            "fk_crm_line_cost_receipt", "crm_stock_movements", ["cost_receipt_movement_id"], ["id"]
        )


def downgrade():
    connection = op.get_bind()
    if connection.dialect.name == "postgresql":
        op.execute("LOCK TABLE crm_order_lines IN ACCESS EXCLUSIVE MODE")
    else:
        op.execute("UPDATE crm_order_lines SET issued = issued WHERE 1 = 0")
    if connection.scalar(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM crm_order_lines WHERE cost_receipt_movement_id IS NOT NULL)"
        )
    ):
        raise RuntimeError("В заказах есть ссылки на приходные накладные. Сохраните текущую схему.")
    with op.batch_alter_table("crm_order_lines") as batch:
        batch.drop_constraint("fk_crm_line_cost_receipt", type_="foreignkey")
        batch.drop_column("cost_receipt_movement_id")
