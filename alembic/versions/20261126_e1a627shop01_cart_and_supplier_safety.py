"""Preserve cart history while consolidating each owner's offers and recording delivery windows."""

import hashlib

import sqlalchemy as sa

from alembic import op

revision = "e1a627shop01"
down_revision = "d94b52fa08c3"
branch_labels = None
depends_on = None


def upgrade():
    op.create_index(
        "ix_price_offers_generation", "price_offers", ["provider", "query_code", "fetched_at"]
    )
    for name, column_type in (
        ("merged_into_id", sa.Integer()),
        ("before_merge_qty", sa.Integer()),
        ("offer_digest", sa.String(64)),
    ):
        op.add_column("cart_items", sa.Column(name, column_type))
    for table in ("cart_items", "order_items"):
        op.add_column(table, sa.Column("delivery_time_max", sa.DateTime(timezone=True)))

    # Orders and cached offers remain untouched. Preserve every original cart row,
    # its owner and original quantity. The newest row supplies the active snapshot.
    op.execute("""
        WITH grouped AS (
            SELECT id, MAX(id) OVER w AS keeper, COUNT(*) OVER w AS copies, SUM(qty) OVER w AS total
            FROM cart_items
            WINDOW w AS (
                PARTITION BY customer_id, CASE WHEN customer_id IS NULL THEN cart_token END,
                    provider, offer_key, CASE WHEN customer_id IS NULL AND cart_token IS NULL THEN id END
            )
        )
        UPDATE cart_items SET
            before_merge_qty = qty,
            merged_into_id = CASE WHEN grouped.keeper <> cart_items.id THEN grouped.keeper END,
            qty = CASE WHEN grouped.keeper = cart_items.id THEN grouped.total ELSE qty END
        FROM grouped WHERE grouped.id = cart_items.id AND grouped.copies > 1
    """)
    connection = op.get_bind()
    if connection.dialect.name == "postgresql":
        op.execute(
            "UPDATE cart_items SET offer_digest = encode(sha256(convert_to(offer_key, 'UTF8')), 'hex')"
        )
    else:
        carts = sa.table(
            "cart_items", sa.column("id"), sa.column("offer_key"), sa.column("offer_digest")
        )
        for row in connection.execute(sa.select(carts.c.id, carts.c.offer_key)):
            connection.execute(
                carts.update()
                .where(carts.c.id == row.id)
                .values(offer_digest=hashlib.sha256(row.offer_key.encode()).hexdigest())
            )
    with op.batch_alter_table("cart_items") as batch:
        batch.alter_column("offer_digest", existing_type=sa.String(64), nullable=False)
    for owner, name, condition in (
        ("customer_id", "uq_cart_customer_offer", "merged_into_id IS NULL"),
        ("cart_token", "uq_cart_guest_offer", "merged_into_id IS NULL AND customer_id IS NULL"),
    ):
        op.create_index(
            name,
            "cart_items",
            [owner, "provider", "offer_digest"],
            unique=True,
            postgresql_where=sa.text(condition),
            sqlite_where=sa.text(condition),
        )


def downgrade():
    connection = op.get_bind()
    for table in ("order_items", "cart_items"):
        if connection.scalar(
            sa.text(f"SELECT 1 FROM {table} WHERE delivery_time_max IS NOT NULL LIMIT 1")
        ):
            raise RuntimeError("Нельзя удалить сохранённую верхнюю дату поставки.")
    # A consumed or edited cart cannot safely be split back into its historical
    # lines. Refuse the schema reversal in that case instead of resurrecting it.
    changed = connection.scalar(
        sa.text("""
        SELECT COUNT(*) FROM (
            SELECT merged_into_id AS keeper, customer_id, cart_token, SUM(before_merge_qty) AS extra
            FROM cart_items WHERE merged_into_id IS NOT NULL GROUP BY merged_into_id, customer_id, cart_token
        ) history LEFT JOIN cart_items c ON c.id = history.keeper
        WHERE c.id IS NULL OR c.before_merge_qty IS NULL OR c.qty <> c.before_merge_qty + history.extra
           OR c.customer_id IS DISTINCT FROM history.customer_id
           OR (c.customer_id IS NULL AND c.cart_token IS DISTINCT FROM history.cart_token)
    """)
    )
    if changed:
        raise RuntimeError(
            "Нельзя восстановить прежнюю схему: объединённые корзины уже изменились."
        )
    op.drop_index("ix_price_offers_generation", table_name="price_offers")
    op.drop_index("uq_cart_guest_offer", table_name="cart_items")
    op.drop_index("uq_cart_customer_offer", table_name="cart_items")
    op.execute("UPDATE cart_items SET qty = before_merge_qty WHERE before_merge_qty IS NOT NULL")
    with op.batch_alter_table("cart_items") as batch:
        for column in ("offer_digest", "merged_into_id", "before_merge_qty", "delivery_time_max"):
            batch.drop_column(column)
    op.drop_column("order_items", "delivery_time_max")
