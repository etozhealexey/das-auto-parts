"""Фактические возвраты, исправления накладных и версии карточек CRM."""

import sqlalchemy as sa

from alembic import op

revision = "e2b627crm002"
down_revision = "e1a627shop01"
branch_labels = None
depends_on = None


def upgrade():
    for table in ("crm_products", "crm_parties"):
        op.add_column(table, sa.Column("version", sa.Integer(), server_default="1", nullable=False))
    with op.batch_alter_table("crm_stock_documents") as batch:
        batch.add_column(sa.Column("correction_of", sa.Integer(), nullable=True))
        batch.create_foreign_key(
            "fk_crm_stock_correction", "crm_stock_documents", ["correction_of"], ["id"]
        )
        batch.create_index("ix_crm_stock_documents_correction_of", ["correction_of"])
    op.add_column("crm_stock_movements", sa.Column("supplier_amount", sa.Numeric(16, 2)))
    op.create_table(
        "crm_return_credits",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("return_line_id", sa.Integer(), sa.ForeignKey("return_lines.id"), nullable=False),
        sa.Column("qty", sa.Integer(), nullable=False),
        sa.Column("price", sa.Numeric(12, 2), nullable=False),
        sa.Column("cost", sa.Numeric(12, 2), nullable=False),
        sa.Column("stock_basis", sa.Numeric(16, 2)),
        sa.Column("stock_document_id", sa.Integer(), sa.ForeignKey("crm_stock_documents.id")),
        sa.Column("reversal_of", sa.Integer(), sa.ForeignKey("crm_return_credits.id"), unique=True),
        sa.Column("actor_id", sa.Integer(), sa.ForeignKey("customers.id"), nullable=False),
        sa.Column("reason", sa.String(500), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "(reversal_of IS NULL AND qty > 0) OR (reversal_of IS NOT NULL AND qty < 0)",
            name="ck_crm_credit_qty",
        ),
    )
    for col in ("return_line_id", "created_at"):
        op.create_index("ix_crm_return_credits_" + col, "crm_return_credits", [col])


def downgrade():
    op.drop_table("crm_return_credits")
    op.drop_column("crm_stock_movements", "supplier_amount")
    with op.batch_alter_table("crm_stock_documents") as batch:
        batch.drop_index("ix_crm_stock_documents_correction_of")
        batch.drop_constraint("fk_crm_stock_correction", type_="foreignkey")
        batch.drop_column("correction_of")
    for table in ("crm_products", "crm_parties"):
        op.drop_column(table, "version")
