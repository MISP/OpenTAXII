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
    except json.JSONDecodeError as e:
        raise ValidationError(f"Invalid json: {str(e)}") from e
    if "objects" not in data:
        raise ValidationError("No objects")
    for item in data["objects"]:
        try:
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
        except STIXError as e:
            raise ValidationError(
                f"Invalid stix object: {json.dumps(item)}; {str(e)}"
            ) from e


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
