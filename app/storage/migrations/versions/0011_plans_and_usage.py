"""Plans: an account's subscription, its history, and its counted usage.

Three new, empty tables: `subscriptions`, `subscription_changes` and `usage_events`. No existing table, row or id is
read or changed, and no account is given a plan (an account without a row is on the default plan).

`additive`: the version before this one runs unchanged on a database that has these tables, so
`python -m app.storage.migrate step-back` may undo the revision by moving the version marker alone (docs/deployment.md).
`downgrade` drops the tables, and only while all three are empty.

0010 is reserved for the school isolation change; this revision is to follow it once that is merged.

Revision ID: 0011_plans_and_usage
Revises: 0009_identity_foundation
Create Date: 2027-01-01 19:30:00
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = '0011_plans_and_usage'
down_revision = '0009_identity_foundation'
branch_labels = None
depends_on = None
additive = True

COLUMNS = {
    'subscriptions': {'user_id', 'plan', 'source', 'updated_at'},
    'subscription_changes': {'seq', 'user_id', 'plan', 'previous', 'source', 'at'},
    'usage_events': {'event_id', 'user_id', 'kind', 'plan', 'period', 'state', 'task_id',
                     'student_id', 'credit_id', 'round', 'joined', 'created_at', 'updated_at'},
}
TABLES = tuple(COLUMNS)


def upgrade() -> None:
    # A database adopted from `create_all`, or stepped back from this revision, has them already.
    inspector = sa.inspect(op.get_bind())
    present = set(inspector.get_table_names()) & set(COLUMNS)
    for table in sorted(present):
        if missing := COLUMNS[table] - {c['name'] for c in inspector.get_columns(table)}:
            raise RuntimeError(f"the database already has a table {table!r} that is not this application's (it has no "
                               f"{', '.join(sorted(missing))}); move it to another database or schema first")
    if 'subscriptions' not in present:
        op.create_table('subscriptions',
        sa.Column('user_id', sa.String(length=128), nullable=False),
        sa.Column('plan', sa.String(length=16), nullable=False),
        sa.Column('source', sa.String(length=64), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(['user_id'], ['users.user_id'], ),
        sa.PrimaryKeyConstraint('user_id')
        )
    if 'subscription_changes' not in present:
        op.create_table('subscription_changes',
        sa.Column('seq', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('user_id', sa.String(length=128), nullable=False),
        sa.Column('plan', sa.String(length=16), nullable=False),
        sa.Column('previous', sa.String(length=16), nullable=True),
        sa.Column('source', sa.String(length=64), nullable=False),
        sa.Column('at', sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(['user_id'], ['users.user_id'], ),
        sa.PrimaryKeyConstraint('seq')
        )
        op.create_index(op.f('ix_subscription_changes_user_id'), 'subscription_changes', ['user_id'], unique=False)
    if 'usage_events' not in present:
        op.create_table('usage_events',
        sa.Column('event_id', sa.String(length=64), nullable=False),
        sa.Column('user_id', sa.String(length=128), nullable=False),
        sa.Column('kind', sa.String(length=16), nullable=False),
        sa.Column('plan', sa.String(length=16), nullable=False),
        sa.Column('period', sa.String(length=7), nullable=False),
        sa.Column('state', sa.String(length=16), nullable=False),
        sa.Column('task_id', sa.String(length=64), nullable=True),
        sa.Column('student_id', sa.String(length=64), nullable=True),
        sa.Column('credit_id', sa.String(length=64), nullable=True),
        sa.Column('round', sa.Integer(), nullable=True),
        sa.Column('joined', sa.Boolean(), server_default=sa.text('false'), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(['user_id'], ['users.user_id'], ),
        sa.PrimaryKeyConstraint('event_id')
        )
        op.create_index(op.f('ix_usage_events_task_id'), 'usage_events', ['task_id'], unique=False)
        op.create_index(op.f('ix_usage_events_credit_id'), 'usage_events', ['credit_id'], unique=False)
        op.create_index('ix_usage_events_user_period', 'usage_events', ['user_id', 'period'], unique=False)
        op.create_index('ix_usage_events_state', 'usage_events', ['state', 'updated_at'], unique=False)


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == 'postgresql':  # no row may be stored between the check and the drop
        op.execute(f"LOCK TABLE {', '.join(TABLES)} IN ACCESS EXCLUSIVE MODE")
    used = [t for t in TABLES if bind.execute(sa.text(f'SELECT 1 FROM {t} LIMIT 1')).first() is not None]
    if used:
        raise RuntimeError(f"the plan tables hold data ({', '.join(used)}) and were not dropped; "
                           "`step-back` without --drop-empty-tables keeps them")
    for table in reversed(TABLES):
        op.drop_table(table)
