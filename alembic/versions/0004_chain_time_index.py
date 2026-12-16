"""index option-chain snapshots by underlying and time (D146)

The engine reads today's snapshots of an underlying every minute (OI filter and chain
strategies): `WHERE underlying = ? AND taken_at >= ? AND taken_at < ? ORDER BY taken_at`.
Once 0003 added an (underlying, expiry) index, SQLite chose it for this query: it then
read EVERY snapshot of the underlying ever recorded and sorted them, twice a minute, and
on the server's disk that took about 20 seconds, so the engine missed its heartbeat each
minute (16 Dec 2026). This index serves the query directly (equality, range and order).

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-16 10:40:00
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NAME = "ix_option_chain_snapshots_underlying_taken_at"


def upgrade() -> None:
    # it may already exist when it was created by hand to stop the stalls before an update
    have = {i["name"] for i in sa.inspect(op.get_bind()).get_indexes("option_chain_snapshots")}
    if NAME in have:
        return
    with op.batch_alter_table("option_chain_snapshots", schema=None) as batch_op:
        batch_op.create_index(NAME, ["underlying", "taken_at"], unique=False)


def downgrade() -> None:
    with op.batch_alter_table("option_chain_snapshots", schema=None) as batch_op:
        batch_op.drop_index(NAME)
