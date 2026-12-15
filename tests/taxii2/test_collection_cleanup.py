import datetime
from uuid import uuid4

import pytest

from opentaxii.cli.persistence import collection_cleanup
from opentaxii.local import context
from opentaxii.persistence.exceptions import NoWritePermission
from opentaxii.persistence.sqldb.taxii2models import STIXObject
from tests.taxii2.utils import COLLECTIONS, NOW, STIX_OBJECTS

COLLECTION = COLLECTIONS[5]
CUTOFF = NOW + datetime.timedelta(seconds=2)
PLUS_TWO = datetime.timezone(datetime.timedelta(hours=2))


def stored_versions(api):
    return {
        (row.collection_id, row.id, row.version)
        for row in api.db.session.query(STIXObject)
    }


@pytest.mark.parametrize(
    "rules, removed",
    [
        ({"before": CUTOFF.astimezone(PLUS_TWO)}, 1),
        ({"before": NOW}, 0),
        ({"before": NOW + datetime.timedelta(days=1)}, 3),
        ({"keep": 1}, 2),
        ({"keep": 3}, 0),
        ({"keep": 10}, 0),
        ({"before": CUTOFF, "keep": 1}, 1),
        ({"before": CUTOFF, "keep": 1, "match_any": True}, 2),
        ({"before": CUTOFF, "keep": 10, "match_any": True}, 1),
        ({"before": CUTOFF, "keep": 10}, 0),
        ({"before": NOW + datetime.timedelta(days=1), "keep": 2}, 1),
    ],
)
def test_cleanup_collection(taxii2_sqldb_api, db_stix_objects, rules, removed):
    api = taxii2_sqldb_api
    original = stored_versions(api)
    assert api.cleanup_collection(COLLECTION.id, **rules) == removed
    assert stored_versions(api) == original
    assert api.cleanup_collection(COLLECTION.id, dry_run=False, **rules) == removed
    api.db.session.rollback()
    assert stored_versions(api) == {
        (row.collection_id, row.id, row.version) for row in STIX_OBJECTS[removed:]
    }
    assert api.cleanup_collection(COLLECTION.id, **rules) == 0


def test_cleanup_tied_arrival_times(taxii2_sqldb_api, db_stix_objects):
    api = taxii2_sqldb_api
    api.db.session.query(STIXObject).filter_by(collection_id=COLLECTION.id).update(
        {STIXObject.date_added: NOW}
    )
    api.db.session.commit()
    # The first and third entries share an ID. The first is the newer version.
    assert api.cleanup_collection(COLLECTION.id, keep=2, dry_run=False) == 1
    assert stored_versions(api) == {
        (row.collection_id, row.id, row.version)
        for row in STIX_OBJECTS
        if row is not STIX_OBJECTS[2]
    }


@pytest.mark.parametrize(
    "rules",
    [
        {},
        {"keep": 0},
        {"keep": -1},
        {"keep": True},
        {"keep": 1.5},
        {"before": NOW.replace(tzinfo=None)},
        {"keep": 1, "dry_run": None},
        {"keep": 1, "match_any": "false"},
    ],
)
def test_cleanup_invalid_rules(taxii2_sqldb_api, rules):
    with pytest.raises(ValueError):
        taxii2_sqldb_api.cleanup_collection(COLLECTION.id, **rules)


def test_cleanup_requires_write_permission(app, db_stix_objects, monkeypatch):
    public = COLLECTIONS[6]
    monkeypatch.setattr(context, "account", None, raising=False)
    with pytest.raises(NoWritePermission):
        app.taxii_server.servers.taxii2.persistence.cleanup_collection(
            public.api_root_id, str(public.id), before=CUTOFF, dry_run=False
        )


def test_cleanup_cli(app, db_stix_objects, monkeypatch, capsys):
    monkeypatch.setattr("opentaxii.cli.persistence.app", app)
    args = [
        "cleanup",
        "--rootid",
        str(COLLECTION.api_root_id),
        "--collection",
        COLLECTION.alias,
        "--keep",
        "1",
        "--before",
        CUTOFF.isoformat(),
    ]
    monkeypatch.setattr("sys.argv", args)
    collection_cleanup()
    assert "would delete 1 " in capsys.readouterr().out
    monkeypatch.setattr("sys.argv", args + ["--apply"])
    collection_cleanup()
    assert "Deleted 1 " in capsys.readouterr().out
    monkeypatch.setattr("sys.argv", args + ["--dry-run"])
    collection_cleanup()
    assert "would delete 0 " in capsys.readouterr().out
    monkeypatch.setattr("sys.argv", args + ["--match-any"])
    collection_cleanup()
    assert "would delete 1 " in capsys.readouterr().out


@pytest.mark.parametrize(
    "options",
    [
        [],
        ["--keep", "0"],
        ["--before", "2026-01-01T00:00:00"],
        ["--before", "invalid"],
        ["--keep", "1", "--dry-run", "--apply"],
        ["--keep", "1", "--collection", str(uuid4())],
    ],
)
def test_cleanup_cli_errors(app, db_stix_objects, monkeypatch, options):
    monkeypatch.setattr("opentaxii.cli.persistence.app", app)
    monkeypatch.setattr(
        "sys.argv",
        [
            "cleanup",
            "-r",
            str(COLLECTION.api_root_id),
            "-c",
            str(COLLECTION.id),
            *options,
        ],
    )
    with pytest.raises(SystemExit) as exc:
        collection_cleanup()
    assert exc.value.code == 2
