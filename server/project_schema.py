"""Add the project registry independently of upstream Alembic revisions."""

from db import Base, engine
from sqlalchemy import JSON, String, Text
from sqlalchemy.orm import Mapped, mapped_column


class Project(Base):
    __tablename__ = "dashboard_projects"

    id: Mapped[str] = mapped_column(String(48), primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    description: Mapped[str] = mapped_column(Text)
    instructions: Mapped[str] = mapped_column(Text)
    repository: Mapped[str] = mapped_column(String(140))
    branch: Mapped[str] = mapped_column(String(200))
    paths: Mapped[list[str]] = mapped_column(JSON)
    last_sync: Mapped[dict | None] = mapped_column(JSON, nullable=True)


if __name__ == "__main__":
    Project.__table__.create(engine, checkfirst=True)
