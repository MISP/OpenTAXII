"""Taxii2 validation functions."""

import datetime
import json
from copy import copy
from functools import partial
from typing import Mapping, Union

import structlog
from marshmallow import Schema, fields
from marshmallow.validate import Range
from stix2 import parse
from stix2.exceptions import (
    AtLeastOnePropertyError,
    MissingPropertiesError,
    MutuallyExclusivePropertiesError,
    STIXError,
)
from stix2.properties import ListProperty, ObjectReferenceProperty, ReferenceProperty

from opentaxii.persistence.api import OpenTAXII2PersistenceAPI
from opentaxii.persistence.sqldb.taxii2models import STIXObject
from opentaxii.taxii2.exceptions import ValidationError
from opentaxii.taxii2.utils import DATETIMEFORMAT, get_object_version

log = structlog.get_logger(__name__)


def _is_reference(property_definition) -> bool:
    if isinstance(property_definition, ListProperty):
        property_definition = property_definition.contained
    return isinstance(property_definition, (ReferenceProperty, ObjectReferenceProperty))


def _validate_with_missing_references(item, allow_custom, error) -> None:
    stix_class = error.cls
    if (
        not isinstance(item, dict)
        or getattr(stix_class, "_type", None) != item.get("type")
        or not item.get("id")
        or not item.get("spec_version")
    ):
        raise error

    properties = stix_class._properties.copy()
    missing_references: set[str] = set()
    if isinstance(error, MissingPropertiesError):
        for name in error.properties:
            if not _is_reference(properties.get(name)) or item.get(name) not in (
                None,
                [],
            ):
                raise error
            properties[name] = copy(properties[name])
            properties[name].required = False
            missing_references.add(name)

    # Keep the original STIX class so its constructor and constraints run as usual.
    # These overrides belong to a throwaway instance and never change stix2's registry.
    stix_object = stix_class.__new__(stix_class)
    stix_object._properties = properties

    def check_reference_alternatives(check, property_names=None, *args):
        try:
            check(property_names, *args)
        except (AtLeastOnePropertyError, MutuallyExclusivePropertiesError):
            if property_names is None or any(
                name in stix_object for name in property_names
            ):
                raise
            references = {
                name for name in property_names if _is_reference(properties.get(name))
            }
            if not references:
                raise
            missing_references.update(references)

    stix_object._check_at_least_one_property = partial(
        check_reference_alternatives, stix_object._check_at_least_one_property
    )
    stix_object._check_mutually_exclusive_properties = partial(
        check_reference_alternatives, stix_object._check_mutually_exclusive_properties
    )
    try:
        stix_class.__init__(
            stix_object, allow_custom=allow_custom, interoperability=False, **item
        )
        get_object_version(item)
    except (TypeError, ValueError) as validation_error:
        raise STIXError(str(validation_error)) from validation_error
    if not missing_references:
        raise error

    log.warning(
        "taxii2.stix.missing_references",
        stix_id=item["id"],
        stix_type=item["type"],
        properties=sorted(missing_references),
    )


def validate_envelope(
    json_data: Union[str, bytes],
    allow_custom: bool = False,
    *,
    enforce_required_references: bool = False,
) -> None:
    """
    Validate if ``json_data`` is a valid taxii2 envelope.

    :param json_data: the data to check
    :param allow_custom: if true, allow non-standard stix types
    :param enforce_required_references: if true, reject missing STIX references
    """
    if not json_data:
        raise ValidationError("No data")
    try:
        data = json.loads(json_data)
    # JSONDecodeError, and UnicodeDecodeError for bytes that are not UTF-8.
    except (ValueError, RecursionError) as e:
        raise ValidationError(f"Invalid json: {str(e)}") from e
    if not isinstance(data, dict) or "objects" not in data:
        raise ValidationError("No objects")
    if not isinstance(data["objects"], list):
        raise ValidationError("Invalid objects: not a list")
    for item in data["objects"]:
        # Any exception makes the object invalid: a server error (HTTP 500)
        # would hide which object is wrong. Besides STIXError, stix2 raises
        # plain ValueError (constraints between two properties before 3.0.2,
        # anything that is not a JSON object), and TypeError, AttributeError
        # or KeyError in other places.
        try:
            _validate_object(item, allow_custom, enforce_required_references)
        except Exception as e:
            if not isinstance(e, (STIXError, ValueError)):
                log.warning(
                    "taxii2.stix.unexpected_error",
                    error_type=type(e).__name__,
                    exc_info=True,
                )
            raise ValidationError(
                f"Invalid stix object: {_dump(item)}; {_describe(e)}"
            ) from e


def _validate_object(item, allow_custom, enforce_required_references) -> None:
    if not isinstance(item, dict):
        raise ValueError("not a JSON object")
    try:
        parse(item, allow_custom)
    except (
        MissingPropertiesError,
        AtLeastOnePropertyError,
        MutuallyExclusivePropertiesError,
    ) as error:
        if enforce_required_references:
            raise
        _validate_with_missing_references(item, allow_custom, error)
    _check_storable(item)


def _check_storable(item: dict) -> None:
    """
    Check what the persistence API reads from each object, beyond stix2.

    stix2 accepts objects the persistence API cannot store: it makes up a
    missing ``id``, accepts timestamps without fractional seconds, and with
    ``allow_custom`` returns objects of a type it does not know unchecked.
    """
    for name in ("id", "spec_version"):
        value = item.get(name)
        if not isinstance(value, str):
            raise ValueError(f"'{name}' is missing or not a string")
        # As STIX identifiers and versions are. Other characters break some
        # databases: surrogates all of them, NUL PostgreSQL.
        if not (value.isascii() and value.isprintable()):
            raise ValueError(f"'{name}' has characters other than printable ASCII")
    # The columns add_objects stores them in: SQLite takes longer values, MySQL
    # and PostgreSQL refuse them.
    columns = STIXObject.__table__.c
    for name, column, value in (
        ("'id'", "id", item["id"]),
        ("the type in 'id'", "type", item["id"].split("--")[0]),
        ("'spec_version'", "spec_version", item["spec_version"]),
    ):
        # String columns, whose type has a length.
        length = columns[column].type.length  # type: ignore[attr-defined]
        if len(value) > length:
            raise ValueError(f"{name} is longer than {length} characters")
    try:
        get_object_version(item)
    except (TypeError, ValueError) as e:
        name = "modified" if "modified" in item else "created"
        raise ValueError(
            f"'{name}' is not a timestamp like 2016-04-06T20:03:48.000Z: {e}"
        ) from e


def _describe(error: Exception) -> str:
    if isinstance(error, (STIXError, ValueError)):
        return str(error)
    return f"{type(error).__name__}: {error}"


def _dump(item) -> str:
    try:
        return json.dumps(item)
    except (TypeError, ValueError, RecursionError):
        return repr(item)


class Taxii2DateTime(fields.DateTime):
    """Taxii2 formatting compliant datetime field."""

    DEFAULT_FORMAT = DATETIMEFORMAT

    def _deserialize(self, value, attr, data, **kwargs):
        value = super()._deserialize(value, attr, data, **kwargs)
        return value.replace(tzinfo=datetime.timezone.utc)


class Taxii2Next(fields.Field):
    """Implemenatation of the taxii2 `next` query param."""

    def _deserialize(self, value, attr, data, **kwargs):
        value = super()._deserialize(value, attr, data, **kwargs)
        try:
            value = (
                self.parent.persistence_api.parse_next_param(  # type:ignore[union-attr]
                    value
                )
            )
        except:  # noqa
            raise ValidationError("Not a valid value.")
        return value


class Taxii2Filter(fields.Field):
    """General taxii2 filter implementation."""

    def _deserialize(self, value, attr, data, **kwargs):
        value = super()._deserialize(value, attr, data, **kwargs)
        return value.split(",")


class Taxii2VersionFilter(Taxii2Filter):
    """Taxii2 compliant version filter."""

    def _deserialize(self, value, attr, data, **kwargs):
        values = super()._deserialize(value, attr, data, **kwargs)
        new_values = []
        for value in values:
            if value not in ["first", "last", "all"]:
                try:
                    value = datetime.datetime.strptime(value, DATETIMEFORMAT).replace(
                        tzinfo=datetime.timezone.utc
                    )
                except ValueError:
                    pass
            new_values.append(value)
        return new_values


class PersistenceApiMxin:
    """Store persistence api on schema instance, to reference in `Taxii2Next`"""

    def __init__(self, persistence_api: OpenTAXII2PersistenceAPI, *args, **kwargs):
        self.persistence_api = persistence_api
        super().__init__(*args, **kwargs)


class VersionFilterParamsSchema(PersistenceApiMxin, Schema):
    """Schema for the versions endpoint filters."""

    limit = fields.Int(validate=Range(min=1))
    added_after = Taxii2DateTime()
    next_kwargs = Taxii2Next(data_key="next")
    match_spec_version = Taxii2Filter(data_key="match[spec_version]")


class ObjectFilterParamsSchema(PersistenceApiMxin, Schema):
    """Schema for the object endpoint filters."""

    limit = fields.Int(validate=Range(min=1))
    added_after = Taxii2DateTime()
    next_kwargs = Taxii2Next(data_key="next")
    match_spec_version = Taxii2Filter(data_key="match[spec_version]")
    match_version = Taxii2VersionFilter(data_key="match[version]")


class ListFilterParamsSchema(PersistenceApiMxin, Schema):
    """Schema for the object list endpoint filters."""

    limit = fields.Int(validate=Range(min=1))
    added_after = Taxii2DateTime()
    next_kwargs = Taxii2Next(data_key="next")
    match_spec_version = Taxii2Filter(data_key="match[spec_version]")
    match_version = Taxii2VersionFilter(data_key="match[version]")
    match_id = Taxii2Filter(data_key="match[id]")
    match_type = Taxii2Filter(data_key="match[type]")


class DeleteFilterParamsSchema(Schema):
    """Schema for the object delete endpoint filters."""

    match_version = Taxii2VersionFilter(data_key="match[version]")
    match_spec_version = Taxii2Filter(data_key="match[spec_version]")


def validate_object_filter_params(
    filter_params: Mapping, persistence_api: OpenTAXII2PersistenceAPI
) -> dict:
    """Validate and load filter params for the object endpoint."""
    parsed_params = ObjectFilterParamsSchema(persistence_api).load(filter_params)
    return parsed_params


def validate_list_filter_params(
    filter_params: Mapping, persistence_api: OpenTAXII2PersistenceAPI
) -> dict:
    """Validate and load filter params for the list endpoint."""
    parsed_params = ListFilterParamsSchema(persistence_api).load(filter_params)
    return parsed_params


def validate_versions_filter_params(
    filter_params: Mapping, persistence_api: OpenTAXII2PersistenceAPI
) -> dict:
    """Validate and load filter params for the versions endpoint."""
    parsed_params = VersionFilterParamsSchema(persistence_api).load(filter_params)
    return parsed_params


def validate_delete_filter_params(filter_params: Mapping) -> dict:
    """Validate and load filter params for the delete endpoint."""
    parsed_params = DeleteFilterParamsSchema().load(filter_params)
    return parsed_params
