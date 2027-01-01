"""Which school each learner record belongs to (school-level isolation).

One new, empty table, `learner_records`. No existing table, row or id is read or changed, and no record is assigned to
a school: the operator does that for existing learners (`python -m app.services.learner_schools`, docs/deployment.md).

`additive`: the version before this one runs unchanged on a database that has the table. It does not know the rule the
table carries, though, so `step_back_refusal` keeps a database from going back to it once it holds learners of more
than one school, or records whose ids only this version can find. `downgrade` drops the table, and only while it is empty.

Revision ID: 0010_learner_records
Revises: 0009_identity_foundation
Create Date: 2027-01-01 20:00:00
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = '0010_learner_records'
down_revision = '0009_identity_foundation'
branch_labels = None
depends_on = None
additive = True

COLUMNS = {'learner_id', 'external_id', 'tenant_id', 'created_at'}


def step_back_refusal(conn: sa.Connection) -> str | None:
    """Why the version before must not start on this database, if it must not."""
    if 'learner_records' not in sa.inspect(conn).get_table_names():
        return None
    schools = conn.execute(sa.text('SELECT count(DISTINCT tenant_id) FROM learner_records')).scalar_one()
    if schools < 2:
        if conn.execute(sa.text("SELECT 1 FROM learner_records WHERE learner_id <> external_id LIMIT 1")).first() is None:
            return None
        return ("learners of a school have records under ids of their own, which the version before cannot find: they "
                "would sign in to an empty account. Fix forward")
    return ("learners of more than one school (or of a school and of none) have records, and the version before lets "
            "a teacher of one read a shared learner's work in another: fix forward")


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if 'learner_records' in inspector.get_table_names():  # adopted from `create_all`, or stepped back
        if missing := COLUMNS - {c['name'] for c in inspector.get_columns('learner_records')}:
            raise RuntimeError("the database already has a table 'learner_records' that is not this application's (it "
                               f"has no {', '.join(sorted(missing))}); move it to another database or schema first")
        return
    op.create_table('learner_records',
    sa.Column('learner_id', sa.String(length=128), nullable=False),
    sa.Column('external_id', sa.String(length=128), nullable=False),
    sa.Column('tenant_id', sa.String(length=128), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.PrimaryKeyConstraint('learner_id'),
    sa.UniqueConstraint('external_id', 'tenant_id', name='uq_learner_records_external_tenant')
    )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == 'postgresql':  # no record may be assigned between the check and the drop
        op.execute('LOCK TABLE learner_records IN ACCESS EXCLUSIVE MODE')
    if bind.execute(sa.text('SELECT 1 FROM learner_records LIMIT 1')).first() is not None:
        raise RuntimeError("learner_records holds data and was not dropped; `step-back` without --drop-empty-tables "
                           "keeps it")
    op.drop_table('learner_records')
