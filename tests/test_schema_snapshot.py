from sqlalchemy import types

from opentaxii.auth.sqldb import models as auth_models
from tests import schema_snapshot


def test_models_match_snapshot():
    problems = schema_snapshot.compare(
        schema_snapshot.load(), schema_snapshot.model_schema(), "models"
    )
    assert not problems, schema_snapshot.report(problems)


def test_database_matches_snapshot(app):
    # The tables opentaxii created on this run's engine (DBTYPE).
    engine = app.taxii_server.auth.api.db.engine
    snapshot = schema_snapshot.load()

    problems = schema_snapshot.compare(
        schema_snapshot.reflectable_facts(snapshot),
        schema_snapshot.database_schema(engine, snapshot),
        "the database",
    )

    assert not problems, schema_snapshot.report(problems)


def test_model_change_is_reported_with_table_and_column(monkeypatch):
    username = auth_models.Base.metadata.tables["accounts"].c.username
    monkeypatch.setattr(username, "nullable", False)
    monkeypatch.setattr(username, "type", types.String(100))

    problems = schema_snapshot.compare(
        schema_snapshot.load(), schema_snapshot.model_schema(), "models"
    )

    assert problems == [
        "accounts.username: nullable is False in models, True in the snapshot",
        "accounts.username: type is 'String(100)' in models, "
        "'String(256)' in the snapshot",
    ]
