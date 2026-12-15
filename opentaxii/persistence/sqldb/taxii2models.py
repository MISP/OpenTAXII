"""Database models for taxii2 entities."""

import datetime
import uuid
from typing import Any, Dict, List, Optional

import sqlalchemy
from sqlalchemy import literal
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from opentaxii.persistence.sqldb.common import GUID, UTCDateTime
from opentaxii.taxii2 import entities


class Base(DeclarativeBase):
    """Declarative base of the TAXII 2 tables."""


class ApiRoot(Base):
    """Database equivalent of `entities.ApiRoot`."""

    __tablename__ = "opentaxii_api_root"

    id: Mapped[uuid.UUID] = mapped_column(GUID, primary_key=True, default=uuid.uuid4)
    default: Mapped[bool] = mapped_column(sqlalchemy.Boolean, nullable=False)
    title: Mapped[str] = mapped_column(
        sqlalchemy.String(100), nullable=False, index=True
    )
    description: Mapped[Optional[str]] = mapped_column(sqlalchemy.Text)
    is_public: Mapped[bool] = mapped_column(sqlalchemy.Boolean, nullable=False)

    collections: Mapped[List["Collection"]] = relationship(back_populates="api_root")

    def set_default(self, session: sqlalchemy.orm.Session):
        """Set this api root as default. Make sure there is always at most 1 default api root."""
        session.query(ApiRoot).filter(ApiRoot.default == literal(True)).update(
            {ApiRoot.default: literal(False)}
        )
        session.query(ApiRoot).filter(ApiRoot.id == self.id).update(
            {ApiRoot.default: literal(True)}
        )

    @classmethod
    def from_entity(cls, entity: entities.ApiRoot):
        """Generate database model from input entity."""
        return cls(**entity.to_dict())


class Job(Base):
    """Database equivalent of `entities.Job`."""

    __tablename__ = "opentaxii_job"

    id: Mapped[uuid.UUID] = mapped_column(GUID, primary_key=True, default=uuid.uuid4)
    api_root_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        GUID, sqlalchemy.ForeignKey("opentaxii_api_root.id", ondelete="CASCADE")
    )
    status: Mapped[Optional[str]] = mapped_column(
        sqlalchemy.Enum("pending", "complete", name="job_status_enum")
    )
    request_timestamp: Mapped[Optional[datetime.datetime]] = mapped_column(
        UTCDateTime, nullable=True
    )
    completed_timestamp: Mapped[Optional[datetime.datetime]] = mapped_column(
        UTCDateTime, nullable=True
    )
    total_count: Mapped[Optional[int]] = mapped_column(
        sqlalchemy.Integer, nullable=True
    )
    success_count: Mapped[Optional[int]] = mapped_column(
        sqlalchemy.Integer, nullable=True
    )
    failure_count: Mapped[Optional[int]] = mapped_column(
        sqlalchemy.Integer, nullable=True
    )
    pending_count: Mapped[Optional[int]] = mapped_column(
        sqlalchemy.Integer, nullable=True
    )

    details: Mapped[List["JobDetail"]] = relationship(back_populates="job")

    __table_args__ = (
        sqlalchemy.Index("ix_opentaxii_job_api_root_id_id", api_root_id, id),
    )

    @classmethod
    def cleanup(cls, session: sqlalchemy.orm.Session) -> int:
        """
        Remove jobs that are >24h old.

        :return: The number of removed jobs.
        """
        jobs = session.query(cls).filter(
            cls.completed_timestamp
            < (
                datetime.datetime.now(datetime.timezone.utc)
                - datetime.timedelta(hours=24)
            )
        )
        return jobs.delete()

    @classmethod
    def from_entity(cls, entity: entities.Job):
        """Generate database model from input entity."""
        kwargs = entity.to_dict()
        kwargs.pop("details")
        return cls(**kwargs)


class JobDetail(Base):
    """Database equivalent of `entities.JobDetail`."""

    __tablename__ = "opentaxii_job_detail"

    id: Mapped[uuid.UUID] = mapped_column(GUID, primary_key=True, default=uuid.uuid4)
    job_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        GUID, sqlalchemy.ForeignKey("opentaxii_job.id", ondelete="CASCADE"), index=True
    )
    stix_id: Mapped[Optional[str]] = mapped_column(sqlalchemy.String(100), index=True)
    version: Mapped[Optional[datetime.datetime]] = mapped_column(UTCDateTime)
    message: Mapped[Optional[str]] = mapped_column(sqlalchemy.Text)
    status: Mapped[Optional[str]] = mapped_column(
        sqlalchemy.Enum("success", "failure", "pending", name="job_detail_status_enum")
    )

    job: Mapped[Optional[Job]] = relationship(back_populates="details")

    @classmethod
    def from_entity(cls, entity: entities.JobDetail):
        """Generate database model from input entity."""
        return cls(**entity.to_dict())


class Collection(Base):
    """Database equivalent of `entities.Collection`."""

    __tablename__ = "opentaxii_collection"

    id: Mapped[uuid.UUID] = mapped_column(GUID, primary_key=True, default=uuid.uuid4)
    api_root_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        GUID, sqlalchemy.ForeignKey("opentaxii_api_root.id", ondelete="CASCADE")
    )
    title: Mapped[str] = mapped_column(
        sqlalchemy.String(100), nullable=False, index=True
    )
    description: Mapped[Optional[str]] = mapped_column(sqlalchemy.Text)
    alias: Mapped[Optional[str]] = mapped_column(sqlalchemy.String(100), nullable=True)
    is_public: Mapped[bool] = mapped_column(sqlalchemy.Boolean, nullable=False)
    is_public_write: Mapped[bool] = mapped_column(sqlalchemy.Boolean, nullable=False)

    api_root: Mapped[Optional[ApiRoot]] = relationship(back_populates="collections")
    objects: Mapped[List["STIXObject"]] = relationship(back_populates="collection")

    __table_args__ = (sqlalchemy.UniqueConstraint(api_root_id, alias),)

    @classmethod
    def from_entity(cls, entity: entities.Collection):
        """Generate database model from input entity."""
        return cls(**entity.to_dict())


class STIXObject(Base):
    """Database equivalent of `entities.STIXObject`."""

    __tablename__ = "opentaxii_stixobject"

    pk: Mapped[uuid.UUID] = mapped_column(GUID, primary_key=True, default=uuid.uuid4)
    id: Mapped[Optional[str]] = mapped_column(sqlalchemy.String(100), index=True)
    collection_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        GUID,
        sqlalchemy.ForeignKey("opentaxii_collection.id", ondelete="CASCADE"),
        index=True,
    )
    type: Mapped[Optional[str]] = mapped_column(sqlalchemy.String(50), index=True)
    # STIX version
    spec_version: Mapped[Optional[str]] = mapped_column(
        sqlalchemy.String(10), index=True
    )
    date_added: Mapped[Optional[datetime.datetime]] = mapped_column(
        UTCDateTime, index=True
    )
    version: Mapped[Optional[datetime.datetime]] = mapped_column(
        UTCDateTime, index=True
    )
    serialized_data: Mapped[Optional[Dict[str, Any]]] = mapped_column(sqlalchemy.JSON)

    collection: Mapped[Optional[Collection]] = relationship(back_populates="objects")

    __table_args__ = (
        sqlalchemy.UniqueConstraint(collection_id, id, version),
        sqlalchemy.Index(
            "ix_opentaxii_stixobject_col_date_added_id", collection_id, date_added, id
        ),
    )

    @classmethod
    def from_entity(cls, entity: entities.STIXObject):
        """Generate database model from input entity."""
        return cls(**entity.to_dict())
