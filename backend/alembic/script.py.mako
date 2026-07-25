"""${message}

Revision ID: ${up_revision}
Revises: ${down_revision | comma,n}
Create Date: ${create_date}

Review checklist before merging a migration:
  * Is every operation reversible? (`downgrade()` must be real, not `pass`.)
  * Does it take a long lock? Prefer `CREATE INDEX CONCURRENTLY` on hot tables.
  * Is it backwards compatible with the currently deployed application version?
    Rolling deploys mean old and new code run simultaneously -- add columns
    nullable first, backfill, then tighten in a follow-up migration.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
${imports if imports else ""}

# revision identifiers, used by Alembic.
revision: str = ${repr(up_revision)}
down_revision: str | None = ${repr(down_revision)}
branch_labels: str | Sequence[str] | None = ${repr(branch_labels)}
depends_on: str | Sequence[str] | None = ${repr(depends_on)}


def upgrade() -> None:
    ${upgrades if upgrades else "pass"}


def downgrade() -> None:
    ${downgrades if downgrades else "pass"}
