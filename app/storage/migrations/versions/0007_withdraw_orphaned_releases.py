"""Issue #59: leaving a class never releases a lesson that is not approved.

Data only, no schema change. Before this revision a lesson PENDING when its learner left (or was removed from) the
approving class was simply no longer held; from now on such a lesson is WITHDRAWN at the moment of leaving, in the same
transaction (`SqlClassRepository.remove`). This revision gives the lessons of learners who left before it the same
state: every PENDING release whose learner is no longer on that class's roster becomes WITHDRAWN (held for good, never
reused, never decided). REJECTED, APPROVED and still-awaited PENDING releases are not touched. Running it again
changes nothing; the downgrade leaves the data as it is (a withdrawn lesson stays held, the safe side).

Revision ID: 0007_withdraw_orphaned_releases
Revises: 0006_shared_state
Create Date: 2026-12-18 16:00:00
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = '0007_withdraw_orphaned_releases'
down_revision = '0006_shared_state'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(sa.text(
        "UPDATE lesson_releases SET status = 'WITHDRAWN', decided_at = CURRENT_TIMESTAMP "
        "WHERE status = 'PENDING' AND NOT EXISTS ("
        "SELECT 1 FROM class_members m "
        "WHERE m.class_id = lesson_releases.class_id AND m.learner_id = lesson_releases.learner_id)"))


def downgrade() -> None:
    pass  # data only: a withdrawn lesson stays held (releasing it again would reopen the hole this closes)
