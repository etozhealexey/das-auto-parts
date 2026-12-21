"""Полнота оценки складских движений и остатков без изменения их сумм."""

import sqlalchemy as sa

from alembic import op

revision = "f10costknown"
down_revision = "f09c08merge1"
branch_labels = None
depends_on = None


def _classify_history(connection):
    # Ранее пустая и нулевая закупка сохранялись одинаково. Нельзя считать
    # старый ноль подтверждением бесплатного поступления. Порядок ID соответствует
    # проведению под блокировкой склада, в том числе для документов одного заказа.
    movements = connection.execute(
        sa.text("""
        SELECT m.id, d.warehouse_id, m.product_id, d.kind, d.order_id, m.qty, m.value
        FROM crm_stock_movements AS m JOIN crm_stock_documents AS d ON d.id = m.document_id
        ORDER BY m.id
    """)
    )
    balances = {}
    unknown_issues = set()
    mark_known = sa.text(
        "UPDATE crm_stock_movements SET cost_known = TRUE WHERE id IN :ids"
    ).bindparams(sa.bindparam("ids", expanding=True))
    for batch in movements.partitions(500):
        known_ids = []
        for mid, warehouse, product, kind, order, qty, value in batch:
            key = warehouse, product
            basis = warehouse, product, order
            previous, missing = balances.get(key, (0, 0))
            remaining = previous + qty
            if qty > 0:
                known = bool(value) and not (kind == "return" and basis in unknown_issues)
                if not known and missing is not None:
                    missing = None if value else missing + qty
            else:
                known = bool(value) and missing == 0
                if kind == "issue" and not known:
                    unknown_issues.add(basis)
                if not remaining:
                    missing = 0
                elif missing != 0:
                    # Старые исправления тоже списывались по средней стоимости.
                    missing = remaining if previous == missing else None
            if known:
                known_ids.append(mid)
            balances[key] = remaining, missing
        if known_ids:
            connection.execute(mark_known, {"ids": known_ids})

    # При неполной истории не выдаём приблизительную оценку за точную.
    if balances:
        connection.execute(
            sa.text("""
                UPDATE crm_stock SET unpriced_qty = :missing
                WHERE warehouse_id = :warehouse AND product_id = :product AND qty = :remaining
            """),
            [
                {"warehouse": w, "product": p, "remaining": qty, "missing": missing}
                for (w, p), (qty, missing) in balances.items()
            ],
        )
    connection.execute(sa.text("UPDATE crm_stock SET unpriced_qty = 0 WHERE qty = 0"))


def upgrade():
    op.add_column("crm_stock", sa.Column("unpriced_qty", sa.Integer(), nullable=True))
    op.add_column(
        "crm_stock",
        sa.Column("unpriced_value", sa.Numeric(16, 2), nullable=False, server_default="0"),
    )
    op.add_column(
        "crm_stock_movements",
        sa.Column("cost_known", sa.Boolean(), server_default=sa.false(), nullable=False),
    )
    _classify_history(op.get_bind())


def downgrade():
    op.drop_column("crm_stock_movements", "cost_known")
    op.drop_column("crm_stock", "unpriced_value")
    op.drop_column("crm_stock", "unpriced_qty")
