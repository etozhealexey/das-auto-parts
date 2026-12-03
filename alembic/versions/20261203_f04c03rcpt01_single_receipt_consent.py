"""Согласие покупателя на чек полного расчёта до передачи товара."""

import sqlalchemy as sa

from alembic import op

revision = "f04c03rcpt01"
down_revision = "f03c30live01"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("tbank_live_attempts", sa.Column("receipt_consent_text", sa.Text()))


def downgrade():
    connection = op.get_bind()
    if connection.dialect.name == "postgresql":
        op.execute("LOCK TABLE tbank_live_attempts IN ACCESS EXCLUSIVE MODE")
    else:
        op.execute("UPDATE tbank_live_attempts SET amount = amount WHERE 1 = 0")
    if connection.scalar(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM tbank_live_attempts WHERE receipt_consent_text IS NOT NULL)"
        )
    ):
        raise RuntimeError("Сохранены согласия покупателей. Для отключения смените режим чеков.")
    op.drop_column("tbank_live_attempts", "receipt_consent_text")
