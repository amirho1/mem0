"""Add the project registry independently of upstream Alembic revisions."""

from datetime import datetime
from uuid import UUID

from db import Base, engine
from sqlalchemy import JSON, DateTime, ForeignKey, Index, String, Text, Uuid, text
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


ACTIVE_JOB = "status IN ('queued', 'running', 'retrying')"


class GitSyncJob(Base):
    __tablename__ = "dashboard_git_sync_jobs"
    __table_args__ = (
        Index(
            "dashboard_git_sync_active_project",
            "project_id",
            unique=True,
            postgresql_where=text(ACTIVE_JOB),
            sqlite_where=text(ACTIVE_JOB),
        ),
        Index("dashboard_git_sync_project_created", "project_id", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey(Project.id, ondelete="CASCADE"))
    status: Mapped[str] = mapped_column(String(12))
    phase: Mapped[str] = mapped_column(String(12))
    inputs: Mapped[dict] = mapped_column(JSON)
    progress: Mapped[dict] = mapped_column(JSON)
    attempts: Mapped[int]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    commit_sha: Mapped[str | None] = mapped_column(String(64))
    tree_sha: Mapped[str | None] = mapped_column(String(64))
    error: Mapped[str | None] = mapped_column(Text)
    result: Mapped[dict | None] = mapped_column(JSON)


class GitCatalog(Base):
    __tablename__ = "dashboard_git_catalogs"

    project_id: Mapped[str] = mapped_column(ForeignKey(Project.id, ondelete="CASCADE"), primary_key=True)
    assets: Mapped[list[dict]] = mapped_column(JSON)
    skipped: Mapped[list[dict]] = mapped_column(JSON)


if __name__ == "__main__":
    Base.metadata.create_all(engine, tables=[Project.__table__, GitSyncJob.__table__, GitCatalog.__table__])
