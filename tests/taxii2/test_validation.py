import json
import platform

import pytest

from opentaxii.taxii2.exceptions import ValidationError
from opentaxii.taxii2.validation import validate_envelope
from tests.utils import conditional

BROKEN_INDICATOR = json.dumps(
    {
        "objects": [
            {
                "type": "indicator",
                "id": "indicator--c410e480-e42b-47d1-9476-85307c12bcbf",
            }
        ]
    }
)
GOOD_INDICATOR_WITH_CONTEXT = json.dumps(
    {
        "objects": [
            {
                "type": "indicator",
                "spec_version": "2.1",
                "id": "indicator--8e2e2d2b-17d4-4cbf-938f-98ee46b3cd3f",
                "created_by_ref": "identity--f431f809-377b-45e0-aa1c-6a4751cae5ff",
                "created": "2016-04-06T20:03:48.000Z",
                "modified": "2016-04-06T20:03:48.000Z",
                "indicator_types": ["malicious-activity"],
                "name": "Poison Ivy Malware",
                "description": "This file is part of Poison Ivy",
                "pattern": "[ file:hashes.'SHA-256' = "
                "'4bac27393bdd9777ce02453256c5577cd02275510b2227f473d03f533924f877' ]",
                "pattern_type": "stix",
                "valid_from": "2016-01-01T00:00:00Z",
            },
            {
                "type": "relationship",
                "spec_version": "2.1",
                "id": "relationship--44298a74-ba52-4f0c-87a3-1824e67d7fad",
                "created_by_ref": "identity--f431f809-377b-45e0-aa1c-6a4751cae5ff",
                "created": "2016-04-06T20:06:37.000Z",
                "modified": "2016-04-06T20:06:37.000Z",
                "relationship_type": "indicates",
                "source_ref": "indicator--8e2e2d2b-17d4-4cbf-938f-98ee46b3cd3f",
                "target_ref": "malware--31b940d4-6f7f-459a-80ea-9c1f17b5891b",
            },
            {
                "type": "malware",
                "spec_version": "2.1",
                "id": "malware--31b940d4-6f7f-459a-80ea-9c1f17b5891b",
                "is_family": True,
                "created": "2016-04-06T20:07:09.000Z",
                "modified": "2016-04-06T20:07:09.000Z",
                "created_by_ref": "identity--f431f809-377b-45e0-aa1c-6a4751cae5ff",
                "name": "Poison Ivy",
                "malware_types": ["trojan"],
            },
        ]
    }
)
CUSTOM_TYPE = json.dumps({"objects": [{"type": "mytype"}]})
CUSTOM_OBJECT_DATA = {
    "type": "x-mytype",
    "spec_version": "2.1",
    "id": "x-mytype--8e2e2d2b-17d4-4cbf-938f-98ee46b3cd3f",
    "created": "2016-04-06T20:03:48.000Z",
    "modified": "2016-04-06T20:03:48.000Z",
}
CUSTOM_OBJECT = json.dumps({"objects": [CUSTOM_OBJECT_DATA]})
# 51 characters: one more than the type column holds.
LONG_CUSTOM_TYPE = "x-" + "a" * 49
CUSTOM_OBJECT_WITHOUT_ID = {"type": "x-mytype", "spec_version": "2.1"}
CUSTOM_OBJECT_WITH_BAD_MODIFIED = {
    "type": "x-mytype",
    "spec_version": "2.1",
    "id": "x-mytype--8e2e2d2b-17d4-4cbf-938f-98ee46b3cd3f",
    "modified": "yesterday",
}
INDICATOR_MODIFIED_WITHOUT_FRACTION = {
    "type": "indicator",
    "spec_version": "2.1",
    "id": "indicator--8e2e2d2b-17d4-4cbf-938f-98ee46b3cd3f",
    "created": "2016-04-06T20:03:48.000Z",
    "modified": "2016-04-06T20:03:48Z",
    "pattern": "[ipv4-addr:value = '1.2.3.4']",
    "pattern_type": "stix",
    "valid_from": "2016-01-01T00:00:00Z",
}
RELATIONSHIP_STOPPING_BEFORE_START = {
    "type": "relationship",
    "spec_version": "2.1",
    "id": "relationship--44298a74-ba52-4f0c-87a3-1824e67d7fad",
    "created": "2016-04-06T20:06:37.000Z",
    "modified": "2016-04-06T20:06:37.000Z",
    "relationship_type": "indicates",
    "source_ref": "indicator--8e2e2d2b-17d4-4cbf-938f-98ee46b3cd3f",
    "target_ref": "malware--31b940d4-6f7f-459a-80ea-9c1f17b5891b",
    "start_time": "2016-04-06T20:06:37.000Z",
    "stop_time": "2016-04-06T20:06:36.000Z",
}

if platform.python_implementation() == "PyPy":
    JSON_ERROR_MESSAGE = "Invalid json: Unexpected 'a': line 1 column 1 (char 0)"
else:
    JSON_ERROR_MESSAGE = "Invalid json: Expecting value: line 1 column 1 (char 0)"


@pytest.mark.parametrize(
    ["json_data", "allow_custom", "raises", "message"],
    [
        (None, False, True, "No data"),
        ("", False, True, "No data"),
        ("{}", False, True, "No objects"),
        ("abcd", False, True, JSON_ERROR_MESSAGE),
        (
            BROKEN_INDICATOR,
            False,
            True,
            'Invalid stix object: {"type": "indicator", "id": "indicator--c410e480-e42b-47d1-9476-85307c12bcbf"};'
            " No values for required properties for Indicator: (labels, pattern).",
        ),
        (GOOD_INDICATOR_WITH_CONTEXT, False, False, ""),
        (
            CUSTOM_TYPE,
            False,
            True,
            'Invalid stix object: {"type": "mytype"}; Can\'t parse unknown object type'
            " 'mytype'! For custom types, use the CustomObject decorator.",
        ),
        (
            CUSTOM_TYPE,
            True,
            True,
            'Invalid stix object: {"type": "mytype"}; \'id\' is missing or not a string',
        ),
        (CUSTOM_OBJECT, True, False, ""),
        (
            json.dumps({"objects": [CUSTOM_OBJECT_WITHOUT_ID]}),
            True,
            True,
            f"Invalid stix object: {json.dumps(CUSTOM_OBJECT_WITHOUT_ID)};"
            " 'id' is missing or not a string",
        ),
        (
            json.dumps({"objects": [CUSTOM_OBJECT_WITH_BAD_MODIFIED]}),
            True,
            True,
            f"Invalid stix object: {json.dumps(CUSTOM_OBJECT_WITH_BAD_MODIFIED)};"
            " 'modified' is not a timestamp like 2016-04-06T20:03:48.000Z:"
            " time data 'yesterday' does not match format '%Y-%m-%dT%H:%M:%S.%fZ'",
        ),
        (
            json.dumps({"objects": [INDICATOR_MODIFIED_WITHOUT_FRACTION]}),
            False,
            True,
            f"Invalid stix object: {json.dumps(INDICATOR_MODIFIED_WITHOUT_FRACTION)};"
            " 'modified' is not a timestamp like 2016-04-06T20:03:48.000Z:"
            " time data '2016-04-06T20:03:48Z' does not match format"
            " '%Y-%m-%dT%H:%M:%S.%fZ'",
        ),
        ("5", False, True, "No objects"),
        ('"objects"', False, True, "No objects"),
        ('{"objects": null}', False, True, "Invalid objects: not a list"),
        (
            '{"objects": {"type": "indicator"}}',
            False,
            True,
            "Invalid objects: not a list",
        ),
        ('{"objects": [5]}', False, True, "Invalid stix object: 5; not a JSON object"),
        (
            '{"objects": [null]}',
            False,
            True,
            "Invalid stix object: null; not a JSON object",
        ),
        (
            json.dumps({"objects": [RELATIONSHIP_STOPPING_BEFORE_START]}),
            False,
            True,
            f"Invalid stix object: {json.dumps(RELATIONSHIP_STOPPING_BEFORE_START)};"
            " relationship--44298a74-ba52-4f0c-87a3-1824e67d7fad 'stop_time' must be later than 'start_time'",
        ),
    ],
)
def test_validate_envelope(json_data, allow_custom, raises, message):
    with conditional(raises, pytest.raises(ValidationError)) as exception:
        validate_envelope(json_data, allow_custom)
    if raises:
        assert str(exception.value) == message


@pytest.mark.parametrize(
    "changes, message",
    [
        ({"id": "x-mytype--\ud800"}, "'id' has characters other than printable ASCII"),
        ({"id": "x-mytype--\x00"}, "'id' has characters other than printable ASCII"),
        (
            {"spec_version": "2.1é"},
            "'spec_version' has characters other than printable ASCII",
        ),
        ({"id": "x-mytype--" + "a" * 91}, "'id' is longer than 100 characters"),
        (
            {
                "type": LONG_CUSTOM_TYPE,
                "id": f"{LONG_CUSTOM_TYPE}--8e2e2d2b-17d4-4cbf-938f-98ee46b3cd3f",
            },
            "the type in 'id' is longer than 50 characters",
        ),
        (
            {"spec_version": "2.1" + "0" * 8},
            "'spec_version' is longer than 10 characters",
        ),
    ],
)
def test_validate_envelope_custom_object_not_storable(changes, message):
    # stix2 returns objects of a type it does not know unchecked.
    item = dict(CUSTOM_OBJECT_DATA, **changes)
    with pytest.raises(ValidationError) as exception:
        validate_envelope(json.dumps({"objects": [item]}), allow_custom=True)
    assert str(exception.value) == f"Invalid stix object: {json.dumps(item)}; {message}"


def test_validate_envelope_not_utf8():
    with pytest.raises(ValidationError) as exception:
        validate_envelope(b'{"objects": []}\xff')
    assert str(exception.value).startswith("Invalid json: ")


@pytest.mark.parametrize(
    "error",
    [
        TypeError("unexpected"),
        AttributeError("unexpected"),
        KeyError("unexpected"),
        RecursionError("unexpected"),
        RuntimeError("unexpected"),
    ],
)
def test_validate_envelope_unexpected_stix2_error(monkeypatch, error):
    def parse(*args, **kwargs):
        raise error

    monkeypatch.setattr("opentaxii.taxii2.validation.parse", parse)
    with pytest.raises(ValidationError) as exception:
        validate_envelope(GOOD_INDICATOR_WITH_CONTEXT)
    assert str(exception.value).startswith('Invalid stix object: {"type": "indicator"')
    assert str(exception.value).endswith(f"; {type(error).__name__}: {error}")
