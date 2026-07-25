"""SQLAlchemy 2.0 ORM models.

Two tables, and the shape of each is driven by its access pattern:

``links``
    Read-mostly, point lookups by ``short_code``. The unique index on
    ``short_code`` doubles as the lookup index and the collision guard.

``click_events``
    Append-only, written by the Celery worker, read only by the analytics
    aggregate. Never updated, never deleted individually -- which makes it a
    natural candidate for time-based partitioning once it grows (see the note
    on ``ix_click_events_occurred_at_link_id``).

We use `Mapped[...]` / `mapped_column` (the 2.0 declarative style) rather than
the legacy `Column` API because it gives mypy real types for every attribute.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    MetaData,
    String,
    Text,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

# Deterministic constraint names. Without this, PostgreSQL invents names and
# Alembic autogenerate produces migrations that cannot be reversed (it does not
# know what to DROP). This is a one-line fix for a whole class of migration pain.
NAMING_CONVENTION = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_N_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    """Declarative base carrying the shared metadata/naming convention."""

    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class Link(Base):
    """A shortened link."""

    __tablename__ = "links"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)

    # 32 chars covers a 7-char generated code and a 20-char custom alias with
    # headroom. A bounded VARCHAR keeps the btree index compact.
    short_code: Mapped[str] = mapped_column(String(32), nullable=False, unique=True, index=True)

    # `Text` rather than VARCHAR(2048): PostgreSQL stores both identically, and
    # the length limit belongs in validation (where it produces a 422) rather
    # than in the schema (where it produces a 500).
    long_url: Mapped[str] = mapped_column(Text, nullable=False)

    # Lets analytics distinguish vanity aliases from generated ones, and lets
    # abuse tooling weight custom aliases higher.
    is_custom: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        # `server_default` (not `default`) so rows inserted by a migration, a
        # bulk load or psql all get a timestamp -- the database is the authority
        # on "now", not whichever pod happened to handle the request.
        server_default=func.now(),
        index=True,
    )

    # Nullable = never expires. Present from day one because retrofitting an
    # expiry column onto a hot table later means a long ACCESS EXCLUSIVE lock.
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    created_by_ip_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)

    click_events: Mapped[list[ClickEvent]] = relationship(
        back_populates="link",
        cascade="all, delete-orphan",
        # Never implicitly load a link's entire click history: for a popular
        # link that is millions of rows. Analytics uses an explicit aggregate.
        lazy="raise",
        passive_deletes=True,
    )

    __table_args__ = (
        CheckConstraint("char_length(short_code) >= 3", name="short_code_min_length"),
        CheckConstraint("char_length(long_url) > 0", name="long_url_not_empty"),
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<Link id={self.id} short_code={self.short_code!r}>"


class ClickEvent(Base):
    """One redirect served. Append-only."""

    __tablename__ = "click_events"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)

    link_id: Mapped[int] = mapped_column(
        BigInteger,
        # ON DELETE CASCADE in the database (not just in the ORM) so deleting a
        # link cannot leave orphans behind, whoever issues the DELETE.
        ForeignKey("links.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    # Denormalised copy of the code. Costs 8-32 bytes per row and saves a join
    # when triaging ("show me the raw events for /abc123") during an incident.
    short_code: Mapped[str] = mapped_column(String(32), nullable=False)

    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    # All attacker-controlled; truncated by the worker before insert.
    referrer: Mapped[str | None] = mapped_column(Text, nullable=True)
    user_agent: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Salted BLAKE2b digest -- see `app.core.security.hash_ip`. We deliberately
    # never store a raw IP address.
    ip_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)

    link: Mapped[Link] = relationship(back_populates="click_events", lazy="raise")

    __table_args__ = (
        # The analytics query is:
        #     WHERE occurred_at >= now() - interval '24 hours' GROUP BY link_id
        # A composite (occurred_at, link_id) index lets PostgreSQL satisfy both
        # the range scan and the grouping from the index alone. Column order
        # matters: the range-scanned column must come first.
        Index("ix_click_events_occurred_at_link_id", "occurred_at", "link_id"),
        # Supports "everything about this one link, newest first".
        Index("ix_click_events_link_id_occurred_at", "link_id", "occurred_at"),
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<ClickEvent id={self.id} short_code={self.short_code!r} at={self.occurred_at}>"
