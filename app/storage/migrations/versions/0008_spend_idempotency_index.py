"""An index on the spend ledger's idempotency key (issue #96).

A generated video whose submission was accepted, or may have been, is never submitted again: every submission looks
its key up among the attempts of all lessons, whatever their state. The existing unique index covers only the attempts
in flight. Only an index: no data changes.

Revision ID: 0008_spend_idempotency_index
Revises: 0007_withdraw_orphaned_releases
Create Date: 2026-12-26 12:00:00
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = '0008_spend_idempotency_index'
down_revision = '0007_withdraw_orphaned_releases'
branch_labels = None
depends_on = None

INDEX = 'ix_spend_entries_idempotency_key'


def upgrade() -> None:
    # A database adopted from `create_all` (app/storage/migrate.py) may have it already.
    present = {i['name'] for i in sa.inspect(op.get_bind()).get_indexes('spend_entries')}
    if INDEX not in present:
        op.create_index(INDEX, 'spend_entries', ['idempotency_key'], unique=False)


def downgrade() -> None:
    op.drop_index(INDEX, table_name='spend_entries')
