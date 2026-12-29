"""claude_usage_scan: the latest counts pushed by the host job (portfolio-site-115)

Revision ID: 024_claude_usage_scan
Revises: 023_stripe_invoice_ids
Create Date: 2026-12-28
"""
from alembic import op

revision = "024_claude_usage_scan"
down_revision = "023_stripe_invoice_ids"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # IF NOT EXISTS: seed.py's create_all makes the same table from the model.
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS claude_usage_scan (
            id INTEGER PRIMARY KEY,
            payload JSON NOT NULL,
            received_at VARCHAR NOT NULL
        )
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS claude_usage_scan")
