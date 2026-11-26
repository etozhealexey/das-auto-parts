"""Return requests and delivery-only default for new orders."""

import sqlalchemy as sa

from alembic import op

revision = "c83a41e9f7b2"
down_revision = "b72f30d8e6a1"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_bind().dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '5s'")
    op.alter_column("orders", "delivery_method", server_default="delivery")
    op.create_table(
        "return_requests",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("order_id", sa.Integer(), sa.ForeignKey("orders.id"), nullable=False),
        sa.Column("customer_id", sa.Integer(), sa.ForeignKey("customers.id"), nullable=False),
        sa.Column("request_key", sa.String(32), nullable=False, unique=True),
        sa.Column("reason", sa.String(1000), nullable=False),
        sa.Column("comment", sa.Text()),
        sa.Column("status", sa.String(20), nullable=False, server_default="new"),
        sa.Column("manager_comment", sa.Text()),
        sa.Column("manager_id", sa.Integer(), sa.ForeignKey("customers.id")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("status IN ('new', 'in_review', 'approved', 'rejected')", name="ck_return_status"),
    )
    op.create_index("ix_return_requests_order_id", "return_requests", ["order_id"])
    op.create_index("ix_return_requests_customer_id", "return_requests", ["customer_id"])
    op.create_table(
        "return_lines",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("return_id", sa.Integer(), sa.ForeignKey("return_requests.id", ondelete="CASCADE"), nullable=False),
        sa.Column("order_item_id", sa.Integer(), sa.ForeignKey("order_items.id"), nullable=False),
        sa.Column("qty", sa.Integer(), nullable=False),
        sa.UniqueConstraint("return_id", "order_item_id", name="uq_return_line_item"),
        sa.CheckConstraint("qty > 0", name="ck_return_line_qty"),
    )
    op.create_index("ix_return_lines_return_id", "return_lines", ["return_id"])
    op.create_index("ix_return_lines_order_item_id", "return_lines", ["order_item_id"])


def downgrade():
    op.drop_table("return_lines")
    op.drop_table("return_requests")
    op.alter_column("orders", "delivery_method", server_default="pickup")
