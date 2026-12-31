"""Accounts beside the learning tables (multi-user identity, PR 1).

Six new, empty tables: `users`, `user_identities`, `user_roles`, `teacher_profiles`, `student_profiles` and
`user_preferences`. No existing table, row or id is read or changed, and no account is made for anyone.

`additive`: the version before this one runs unchanged on a database that has these tables, so
`python -m app.storage.migrate step-back` may undo the revision by moving the version marker alone (docs/deployment.md).
`downgrade` drops the tables, and only while all six are empty.

Revision ID: 0009_identity_foundation
Revises: 0008_spend_idempotency_index
Create Date: 2026-12-28 19:00:00
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = '0009_identity_foundation'
down_revision = '0008_spend_idempotency_index'
branch_labels = None
depends_on = None
additive = True

COLUMNS = {
    'users': {'user_id', 'status', 'display_name', 'created_at', 'updated_at', 'version'},
    'user_identities': {'identity_id', 'user_id', 'issuer', 'subject', 'created_at'},
    'user_roles': {'user_id', 'role', 'granted_by', 'granted_at'},
    'teacher_profiles': {'user_id', 'created_at'},
    'student_profiles': {'user_id', 'created_at'},
    'user_preferences': {'user_id', 'interface_language', 'timezone', 'updated_at', 'version'},
}
TABLES = tuple(COLUMNS)


def upgrade() -> None:
    # A database adopted from `create_all`, or stepped back from this revision, has them already.
    inspector = sa.inspect(op.get_bind())
    present = set(inspector.get_table_names()) & set(COLUMNS)
    for table in sorted(present):
        # More columns are fine: a later version's `create_all` or revision may have added them.
        if missing := COLUMNS[table] - {c['name'] for c in inspector.get_columns(table)}:
            raise RuntimeError(f"the database already has a table {table!r} that is not this application's (it has no "
                               f"{', '.join(sorted(missing))}); move it to another database or schema first")
    if 'users' not in present:
        op.create_table('users',
        sa.Column('user_id', sa.String(length=128), nullable=False),
        sa.Column('status', sa.String(length=16), nullable=False),
        sa.Column('display_name', sa.String(length=200), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('version', sa.Integer(), server_default='1', nullable=False),
        sa.PrimaryKeyConstraint('user_id')
        )
    if 'user_identities' not in present:
        op.create_table('user_identities',
        sa.Column('identity_id', sa.String(length=64), nullable=False),
        sa.Column('user_id', sa.String(length=128), nullable=False),
        sa.Column('issuer', sa.String(length=512), nullable=False),
        sa.Column('subject', sa.String(length=255), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(['user_id'], ['users.user_id'], ),
        sa.PrimaryKeyConstraint('identity_id'),
        sa.UniqueConstraint('issuer', 'subject', name='uq_user_identities_issuer_subject')
        )
        op.create_index(op.f('ix_user_identities_user_id'), 'user_identities', ['user_id'], unique=False)
    if 'user_roles' not in present:
        op.create_table('user_roles',
        sa.Column('user_id', sa.String(length=128), nullable=False),
        sa.Column('role', sa.String(length=32), nullable=False),
        sa.Column('granted_by', sa.String(length=128), nullable=True),
        sa.Column('granted_at', sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(['user_id'], ['users.user_id'], ),
        sa.PrimaryKeyConstraint('user_id', 'role')
        )
    for table in ('teacher_profiles', 'student_profiles'):
        if table not in present:
            op.create_table(table,
            sa.Column('user_id', sa.String(length=128), nullable=False),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
            sa.ForeignKeyConstraint(['user_id'], ['users.user_id'], ),
            sa.PrimaryKeyConstraint('user_id')
            )
    if 'user_preferences' not in present:
        op.create_table('user_preferences',
        sa.Column('user_id', sa.String(length=128), nullable=False),
        sa.Column('interface_language', sa.String(length=35), nullable=True),
        sa.Column('timezone', sa.String(length=64), nullable=True),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('version', sa.Integer(), server_default='1', nullable=False),
        sa.ForeignKeyConstraint(['user_id'], ['users.user_id'], ),
        sa.PrimaryKeyConstraint('user_id')
        )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == 'postgresql':  # no account may be stored between the check and the drop
        op.execute(f"LOCK TABLE {', '.join(TABLES)} IN ACCESS EXCLUSIVE MODE")
    used = [t for t in TABLES if bind.execute(sa.text(f'SELECT 1 FROM {t} LIMIT 1')).first() is not None]
    if used:
        raise RuntimeError(f"the account tables hold data ({', '.join(used)}) and were not dropped; "
                           "`step-back` without --drop-empty-tables keeps them")
    for table in reversed(TABLES):
        op.drop_table(table)
