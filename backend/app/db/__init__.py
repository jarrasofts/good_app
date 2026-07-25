"""Persistence adapters: SQLAlchemy (PostgreSQL) and Redis."""

from app.db.models import Base, ClickEvent, Link

__all__ = ["Base", "ClickEvent", "Link"]
