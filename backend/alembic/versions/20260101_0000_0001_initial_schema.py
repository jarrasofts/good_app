"""Initial schema: links and click_events.

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-01-01 00:00:00+00:00

Design notes
------------
* `BIGINT` identity columns rather than `INTEGER`: a shortener's click table
  crosses 2^31 rows faster than you expect, and changing a primary key type on
  a large live table means hours of downtime.
* `TIMESTAMPTZ` everywhere. `TIMESTAMP` without a zone silently reinterprets
  values when the server timezone changes, which corrupts historical analytics.
* The composite index `(occurred_at, link_id)` is the one the analytics query
  depends on -- see `app.services.analytics_service`.
* `ON DELETE CASCADE` lives in the database, not only in the ORM, so a manual
  `DELETE FROM links` from psql cannot leave orphaned events behind.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0001_initial_schema"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "links",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("short_code", sa.String(length=32), nullable=False),
        sa.Column("long_url", sa.Text(), nullable=False),
        sa.Column(
            "is_custom", sa.Boolean(), nullable=False, server_default=sa.text("false")
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by_ip_hash", sa.String(length=64), nullable=True),
        sa.CheckConstraint(
            "char_length(short_code) >= 3", name=op.f("ck_links_short_code_min_length")
        ),
        sa.CheckConstraint(
            "char_length(long_url) > 0", name=op.f("ck_links_long_url_not_empty")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_links")),
    )
    # UNIQUE index, not a plain one: it is simultaneously the lookup path for
    # every redirect and the concurrency guard that makes optimistic
    # insert-and-retry code-generation correct.
    op.create_index(
        op.f("ix_links_short_code"), "links", ["short_code"], unique=True
    )
    op.create_index(op.f("ix_links_created_at"), "links", ["created_at"], unique=False)

    op.create_table(
        "click_events",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("link_id", sa.BigInteger(), nullable=False),
        sa.Column("short_code", sa.String(length=32), nullable=False),
        sa.Column(
            "occurred_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("referrer", sa.Text(), nullable=True),
        sa.Column("user_agent", sa.Text(), nullable=True),
        sa.Column("ip_hash", sa.String(length=64), nullable=True),
        sa.ForeignKeyConstraint(
            ["link_id"],
            ["links.id"],
            name=op.f("fk_click_events_link_id_links"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_click_events")),
    )
    op.create_index(
        op.f("ix_click_events_link_id"), "click_events", ["link_id"], unique=False
    )
    # Serves `WHERE occurred_at >= :start GROUP BY link_id` from the index alone.
    op.create_index(
        "ix_click_events_occurred_at_link_id",
        "click_events",
        ["occurred_at", "link_id"],
        unique=False,
    )
    # Serves "all clicks for this link, newest first".
    op.create_index(
        "ix_click_events_link_id_occurred_at",
        "click_events",
        ["link_id", "occurred_at"],
        unique=False,
    )


def downgrade() -> None:
    # Reverse order: drop the dependent table before the one it references.
    op.drop_index("ix_click_events_link_id_occurred_at", table_name="click_events")
    op.drop_index("ix_click_events_occurred_at_link_id", table_name="click_events")
    op.drop_index(op.f("ix_click_events_link_id"), table_name="click_events")
    op.drop_table("click_events")

    op.drop_index(op.f("ix_links_created_at"), table_name="links")
    op.drop_index(op.f("ix_links_short_code"), table_name="links")
    op.drop_table("links")
