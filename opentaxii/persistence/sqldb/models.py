import json
from datetime import datetime
from typing import List, Optional

import pytz
from sqlalchemy import schema, types
from sqlalchemy.dialects import mysql
from sqlalchemy.orm import (
    DeclarativeBase,
    DynamicMapped,
    Mapped,
    mapped_column,
    relationship,
    validates,
)

__all__ = [
    'Base',
    'ContentBlock',
    'DataCollection',
    'Service',
    'InboxMessage',
    'ResultSet',
    'Subscription',
]


class Base(DeclarativeBase):
    """Declarative base of the TAXII 1 tables."""


MYSQL_LARGE_BINARY = mysql.MEDIUMBLOB()


def get_utc_now():
    return datetime.utcnow().replace(tzinfo=pytz.UTC)


class AbstractModel(Base):
    __abstract__ = True

    date_created: Mapped[Optional[datetime]] = mapped_column(
        types.DateTime(timezone=True), default=get_utc_now
    )


collection_to_content_block = schema.Table(
    'collection_to_content_block',
    Base.metadata,
    schema.Column(
        'collection_id',
        types.Integer,
        schema.ForeignKey('data_collections.id', ondelete='CASCADE'),
    ),
    schema.Column(
        'content_block_id',
        types.Integer,
        schema.ForeignKey('content_blocks.id', ondelete='CASCADE'),
        index=True,
    ),
    schema.PrimaryKeyConstraint('collection_id', 'content_block_id'),
)


class ContentBlock(AbstractModel):

    __tablename__ = 'content_blocks'

    id: Mapped[int] = mapped_column(types.Integer, primary_key=True)
    message: Mapped[Optional[str]] = mapped_column(types.Text, nullable=True)

    timestamp_label: Mapped[Optional[datetime]] = mapped_column(
        types.DateTime(timezone=True), default=get_utc_now, index=True
    )

    inbox_message_id: Mapped[Optional[int]] = mapped_column(
        types.Integer,
        schema.ForeignKey('inbox_messages.id', onupdate='CASCADE', ondelete='CASCADE'),
        nullable=True,
    )

    content_type = types.LargeBinary().with_variant(MYSQL_LARGE_BINARY, 'mysql')
    content: Mapped[bytes] = mapped_column(content_type, nullable=False)

    binding_id: Mapped[Optional[str]] = mapped_column(types.String(300), index=True)
    binding_subtype: Mapped[Optional[str]] = mapped_column(
        types.String(300), index=True
    )

    collections: DynamicMapped['DataCollection'] = relationship(
        secondary=collection_to_content_block,
        back_populates='content_blocks',
        lazy='dynamic',
    )

    @validates('collections', include_removes=True, include_backrefs=True)
    def _update_volume(self, key, collection, is_remove):
        if is_remove:
            collection.volume = collection.__class__.volume - 1
        else:
            collection.volume = collection.__class__.volume + 1
        return collection

    def __repr__(self):
        return (
            'ContentBlock(id={obj.id}, '
            'inbox_message={obj.inbox_message_id}, '
            'binding={obj.binding_subtype})'
        ).format(obj=self)


service_to_collection = schema.Table(
    'service_to_collection',
    Base.metadata,
    schema.Column(
        'service_id',
        types.String(150),
        schema.ForeignKey('services.id', ondelete='CASCADE'),
    ),
    schema.Column(
        'collection_id',
        types.Integer,
        schema.ForeignKey('data_collections.id', ondelete='CASCADE'),
    ),
    schema.PrimaryKeyConstraint('service_id', 'collection_id'),
)


class Service(AbstractModel):

    __tablename__ = 'services'

    id: Mapped[str] = mapped_column(types.String(150), primary_key=True)
    type: Mapped[Optional[str]] = mapped_column(types.String(150))

    _properties: Mapped[str] = mapped_column(types.Text, nullable=False)

    collections: Mapped[List['DataCollection']] = relationship(
        secondary=service_to_collection, back_populates='services'
    )
    inbox_messages: Mapped[List['InboxMessage']] = relationship(
        back_populates='service'
    )
    subscriptions: Mapped[List['Subscription']] = relationship(back_populates='service')

    date_updated: Mapped[Optional[datetime]] = mapped_column(
        types.DateTime(timezone=True), default=get_utc_now
    )

    @property
    def properties(self):
        return json.loads(self._properties)

    @properties.setter
    def properties(self, properties):
        self._properties = json.dumps(properties)


class DataCollection(AbstractModel):

    __tablename__ = 'data_collections'

    id: Mapped[int] = mapped_column(types.Integer, primary_key=True)
    name: Mapped[Optional[str]] = mapped_column(
        types.String(300), index=True, unique=True
    )
    type: Mapped[Optional[str]] = mapped_column(types.String(150))
    description: Mapped[Optional[str]] = mapped_column(types.Text, nullable=True)

    accept_all_content: Mapped[Optional[bool]] = mapped_column(
        types.Boolean, default=False
    )
    bindings: Mapped[Optional[str]] = mapped_column(types.Text)

    available: Mapped[Optional[bool]] = mapped_column(types.Boolean, default=True)
    volume: Mapped[Optional[int]] = mapped_column(types.Integer, default=0)

    content_blocks: Mapped[List[ContentBlock]] = relationship(
        secondary=collection_to_content_block, back_populates='collections'
    )
    services: Mapped[List[Service]] = relationship(
        secondary=service_to_collection, back_populates='collections'
    )
    result_sets: Mapped[List['ResultSet']] = relationship(back_populates='collection')
    subscriptions: Mapped[List['Subscription']] = relationship(
        back_populates='collection'
    )

    def __repr__(self):
        return 'DataCollection(name={obj.name}, type={obj.type})'.format(obj=self)


class InboxMessage(AbstractModel):

    __tablename__ = 'inbox_messages'

    id: Mapped[int] = mapped_column(types.Integer, primary_key=True)

    message_id: Mapped[Optional[str]] = mapped_column(types.Text)
    result_id: Mapped[Optional[str]] = mapped_column(types.Text, nullable=True)

    record_count: Mapped[Optional[int]] = mapped_column(types.Integer, nullable=True)
    partial_count: Mapped[Optional[bool]] = mapped_column(types.Boolean, default=False)

    subscription_collection_name: Mapped[Optional[str]] = mapped_column(
        types.Text, nullable=True
    )
    subscription_id: Mapped[Optional[str]] = mapped_column(types.Text, nullable=True)

    exclusive_begin_timestamp_label: Mapped[Optional[datetime]] = mapped_column(
        types.DateTime(timezone=True), nullable=True
    )
    inclusive_end_timestamp_label: Mapped[Optional[datetime]] = mapped_column(
        types.DateTime(timezone=True), nullable=True
    )

    original_message_type = types.LargeBinary().with_variant(
        MYSQL_LARGE_BINARY, 'mysql'
    )
    original_message: Mapped[bytes] = mapped_column(
        original_message_type, nullable=False
    )

    content_block_count: Mapped[Optional[int]] = mapped_column(types.Integer)

    # FIXME: should be a proper reference ID
    destination_collections: Mapped[Optional[str]] = mapped_column(
        types.Text, nullable=True
    )

    service_id: Mapped[Optional[str]] = mapped_column(
        types.String(150),
        schema.ForeignKey('services.id', onupdate="CASCADE", ondelete="CASCADE"),
    )

    service: Mapped[Optional[Service]] = relationship(back_populates='inbox_messages')

    def __repr__(self):
        return 'InboxMessage(id={obj.message_id}, created={obj.date_created})'.format(
            obj=self
        )


class ResultSet(AbstractModel):

    __tablename__ = 'result_sets'

    id: Mapped[str] = mapped_column(types.String(150), primary_key=True)

    collection_id: Mapped[Optional[int]] = mapped_column(
        types.Integer,
        schema.ForeignKey(
            'data_collections.id', onupdate='CASCADE', ondelete='CASCADE'
        ),
    )

    collection: Mapped[Optional[DataCollection]] = relationship(
        back_populates='result_sets'
    )

    bindings: Mapped[Optional[str]] = mapped_column(types.Text)

    begin_time: Mapped[Optional[datetime]] = mapped_column(
        types.DateTime(timezone=True), nullable=True
    )
    end_time: Mapped[Optional[datetime]] = mapped_column(
        types.DateTime(timezone=True), nullable=True
    )


class Subscription(AbstractModel):

    __tablename__ = 'subscriptions'

    id: Mapped[str] = mapped_column(types.String(150), primary_key=True)

    collection_id: Mapped[Optional[int]] = mapped_column(
        types.Integer,
        schema.ForeignKey(
            'data_collections.id', onupdate='CASCADE', ondelete='CASCADE'
        ),
    )
    collection: Mapped[Optional[DataCollection]] = relationship(
        back_populates='subscriptions'
    )

    params: Mapped[Optional[str]] = mapped_column(types.Text, nullable=True)

    # FIXME: proper enum type
    status: Mapped[Optional[str]] = mapped_column(types.String(150))

    service_id: Mapped[Optional[str]] = mapped_column(
        types.String(150),
        schema.ForeignKey('services.id', onupdate="CASCADE", ondelete="CASCADE"),
    )
    service: Mapped[Optional[Service]] = relationship(back_populates='subscriptions')
