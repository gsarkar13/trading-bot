"""index option-chain snapshots by underlying and expiry (D134)

The expiry-day flag of chain points looks up whether a contract of an underlying expiring
on a given day was ever snapped; on ordinary days that lookup finds nothing, and without
this index it scanned ten days of rows on every 50-second chain refresh (Codex on PR #79).

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-15 12:30:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("option_chain_snapshots", schema=None) as batch_op:
        batch_op.create_index(
            "ix_option_chain_snapshots_underlying_expiry", ["underlying", "expiry"], unique=False
        )


def downgrade() -> None:
    with op.batch_alter_table("option_chain_snapshots", schema=None) as batch_op:
        batch_op.drop_index("ix_option_chain_snapshots_underlying_expiry")
