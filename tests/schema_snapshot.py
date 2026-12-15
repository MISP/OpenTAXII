"""Database schema snapshot: the schema opentaxii's models define, as plain facts.

``schema_snapshot.yml`` records, for every table of the three model groups
(authentication, TAXII 1 persistence, TAXII 2 persistence), its columns with
their type, nullability and default, its primary key, foreign keys, indexes and
unique constraints. Existing databases were created from these facts, and
opentaxii never alters a table it finds, so ``test_schema_snapshot.py`` fails
when a model change would make new databases differ from existing ones.

The facts are names, generic types and lengths, not rendered DDL, so they stay
the same from one SQLAlchemy version to the next.

When a schema change is intended, regenerate the snapshot from the repository
root and commit it with the change, together with a way to migrate existing
databases::

    uv run python -m tests.schema_snapshot
"""

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import yaml
from sqlalchemy import Enum, MetaData, Table, UniqueConstraint, inspect, types

from opentaxii.auth.sqldb import models as auth_models
from opentaxii.persistence.sqldb import models as taxii1_models
from opentaxii.persistence.sqldb import taxii2models

SNAPSHOT = Path(__file__).with_name("schema_snapshot.yml")
METADATA: list[MetaData] = [
    auth_models.Base.metadata,
    taxii1_models.Base.metadata,
    taxii2models.Base.metadata,
]
# The engines of the test matrix; MariaDB uses SQLAlchemy's mysql dialect.
DIALECTS = ("mysql", "postgresql", "sqlite")

Schema = dict[str, dict[str, Any]]


def model_schema() -> Schema:
    """Describe every table the models define."""
    tables = [table for metadata in METADATA for table in metadata.tables.values()]
    return {_name(table): _table_facts(table) for table in sorted(tables, key=_name)}


def _name(item: Any) -> str:
    # Plain str: SQLAlchemy names are a str subclass that YAML can't write.
    return str(item.name)


def _table_facts(table: Table) -> dict[str, Any]:
    foreign_keys = [
        _foreign_key_facts(constraint) for constraint in table.foreign_key_constraints
    ]
    unique = [
        [_name(column) for column in constraint.columns]
        for constraint in table.constraints
        if isinstance(constraint, UniqueConstraint)
    ]
    return {
        "columns": {
            _name(column): _column_facts(column)
            for column in sorted(table.columns, key=_name)
        },
        "primary_key": [_name(column) for column in table.primary_key.columns],
        "foreign_keys": sorted(foreign_keys, key=str),
        "indexes": {
            _name(index): {
                "columns": [_name(column) for column in index.columns],
                "unique": bool(index.unique),
            }
            for index in sorted(table.indexes, key=_name)
        },
        "unique": sorted(unique),
    }


def _foreign_key_facts(constraint: Any) -> dict[str, Any]:
    referred = ", ".join(_name(element.column) for element in constraint.elements)
    facts = {
        "columns": [_name(column) for column in constraint.columns],
        "references": f"{_name(constraint.referred_table)}({referred})",
    }
    for action in ("ondelete", "onupdate"):
        value = getattr(constraint, action)
        if value is not None:
            facts[action] = value.upper()
    return facts


def _column_facts(column: Any) -> dict[str, Any]:
    declared, variants = _unwrap(column.type)
    facts = {"type": _describe(declared)}
    # What each engine stores: a with_variant() type, or what a TypeDecorator
    # (GUID, UTCDateTime) picks for it.
    for dialect in DIALECTS:
        stored = variants.get(dialect, declared)
        if stored is declared and isinstance(declared, types.TypeDecorator):
            stored = declared.load_dialect_impl(_dialect(dialect))
        if _describe(stored) != facts["type"]:
            facts[dialect] = _describe(stored)
    facts["nullable"] = column.nullable
    if column.default is not None:
        facts["default"] = _describe_default(column.default)
    if column.server_default is not None:
        facts["server_default"] = str(column.server_default.arg)
    return facts


def _unwrap(type_: Any) -> tuple[Any, dict[str, Any]]:
    """Split a column type into the declared type and its dialect variants."""
    # SQLAlchemy 1.4 wraps a with_variant() type in a Variant; 2.x keeps the
    # variants on the type itself.
    if type(type_).__name__ == "Variant":
        return type_.impl, dict(type_.mapping)
    return type_, dict(getattr(type_, "_variant_mapping", {}))


def _dialect(name: str) -> Any:
    """A dialect stand-in for TypeDecorator.load_dialect_impl().

    It keeps the type the decorator asks for instead of adapting it to a
    driver's own subclass, whose name changes between SQLAlchemy versions.
    """
    return SimpleNamespace(name=name, type_descriptor=lambda type_: type_)


def _describe(type_: Any) -> str:
    """Name a type with the parameters that matter to the schema."""
    if isinstance(type_, Enum):
        parameters = [*type_.enums, f"name={type_.name}"]
    else:
        parameters = []
        if getattr(type_, "length", None) is not None:
            parameters.append(str(type_.length))
        if getattr(type_, "timezone", False):
            parameters.append("timezone=True")
        if getattr(type_, "fsp", None) is not None:
            parameters.append(f"fsp={type_.fsp}")
    name = type(type_).__name__
    return f"{name}({', '.join(parameters)})" if parameters else name


def _describe_default(default: Any) -> Any:
    if default.is_callable:
        return f"{default.arg.__name__}()"
    if default.is_scalar:
        return default.arg
    return str(default.arg)


def reflectable_facts(snapshot: Schema) -> Schema:
    """The facts of a snapshot that every engine reports alike when reflected.

    Types are left out: each engine reports its own type for a column (MySQL a
    Boolean as TINYINT, MariaDB JSON as LONGTEXT), and the models already pin
    them. Unique constraints and unique indexes are one fact, since MySQL
    doesn't tell them apart.
    """
    return {
        table: {
            "columns": {
                column: {"nullable": facts["nullable"]}
                for column, facts in table_facts["columns"].items()
            },
            "primary_key": table_facts["primary_key"],
            "foreign_keys": table_facts["foreign_keys"],
            "indexes": table_facts["indexes"],
            "unique": _unique(
                table_facts["unique"],
                [
                    index["columns"]
                    for index in table_facts["indexes"].values()
                    if index["unique"]
                ],
            ),
        }
        for table, table_facts in snapshot.items()
    }


def _unique(*column_lists: list[list[str]]) -> list[list[str]]:
    unique = {tuple(columns) for lists in column_lists for columns in lists}
    return [list(columns) for columns in sorted(unique)]


def database_schema(engine: Any, snapshot: Schema) -> Schema:
    """Reflect the database into the facts of ``reflectable_facts(snapshot)``."""
    inspector = inspect(engine)
    schema = {}
    for table in sorted(inspector.get_table_names()):
        known_indexes = snapshot.get(table, {}).get("indexes", {})
        reflected_indexes = inspector.get_indexes(table)
        schema[table] = {
            "columns": {
                column["name"]: {"nullable": bool(column["nullable"])}
                for column in inspector.get_columns(table)
            },
            "primary_key": inspector.get_pk_constraint(table)["constrained_columns"],
            "foreign_keys": sorted(
                (
                    _reflected_foreign_key(foreign_key)
                    for foreign_key in inspector.get_foreign_keys(table)
                ),
                key=str,
            ),
            # Engines add indexes of their own (MySQL for foreign keys and
            # unique constraints): only the snapshot's are checked.
            "indexes": {
                index["name"]: {
                    "columns": index["column_names"],
                    "unique": bool(index["unique"]),
                }
                for index in reflected_indexes
                if index["name"] in known_indexes
            },
            "unique": _unique(
                [
                    constraint["column_names"]
                    for constraint in inspector.get_unique_constraints(table)
                ],
                [
                    index["column_names"]
                    for index in reflected_indexes
                    if index["unique"]
                ],
            ),
        }
    return schema


def _reflected_foreign_key(foreign_key: dict[str, Any]) -> dict[str, Any]:
    referred = ", ".join(foreign_key["referred_columns"])
    facts = {
        "columns": foreign_key["constrained_columns"],
        "references": f"{foreign_key['referred_table']}({referred})",
    }
    options = foreign_key.get("options") or {}
    for action in ("ondelete", "onupdate"):
        value = (options.get(action) or "").upper()
        if value and value != "NO ACTION":
            facts[action] = value
    return facts


def compare(expected: Schema, actual: Schema, source: str) -> list[str]:
    """List the differences of ``actual`` (from ``source``) to ``expected``."""
    problems = []
    for table in sorted(expected.keys() | actual.keys()):
        if table not in actual:
            problems.append(f"{table}: table in the snapshot, missing from {source}")
        elif table not in expected:
            problems.append(f"{table}: table in {source}, missing from the snapshot")
        else:
            problems.extend(
                _compare_table(table, expected[table], actual[table], source)
            )
    return problems


def _compare_table(table: str, expected: dict, actual: dict, source: str) -> list[str]:
    problems = []
    expected_columns, actual_columns = expected["columns"], actual["columns"]
    for column in sorted(expected_columns.keys() | actual_columns.keys()):
        where = f"{table}.{column}"
        if column not in actual_columns:
            problems.append(f"{where}: column in the snapshot, missing from {source}")
        elif column not in expected_columns:
            problems.append(f"{where}: column in {source}, missing from the snapshot")
        else:
            problems.extend(
                _differences(
                    where, expected_columns[column], actual_columns[column], source
                )
            )
    if expected["primary_key"] != actual["primary_key"]:
        problems.append(
            f"{table}: primary key is {_columns(actual['primary_key'])} in {source}, "
            f"{_columns(expected['primary_key'])} in the snapshot"
        )
    expected_keys, actual_keys = _keys_and_indexes(expected), _keys_and_indexes(actual)
    problems.extend(
        f"{table}: {key} in the snapshot, missing from {source}"
        for key in expected_keys
        if key not in actual_keys
    )
    problems.extend(
        f"{table}: {key} in {source}, missing from the snapshot"
        for key in actual_keys
        if key not in expected_keys
    )
    return problems


def _differences(where: str, expected: dict, actual: dict, source: str) -> list[str]:
    return [
        f"{where}: {key} is {actual.get(key)!r} in {source}, "
        f"{expected.get(key)!r} in the snapshot"
        for key in sorted(expected.keys() | actual.keys())
        if expected.get(key) != actual.get(key)
    ]


def _keys_and_indexes(table_facts: dict[str, Any]) -> list[str]:
    """A table's foreign keys, indexes and unique constraints, one line each."""
    lines = []
    for foreign_key in table_facts["foreign_keys"]:
        line = (
            f"foreign key {_columns(foreign_key['columns'])} "
            f"references {foreign_key['references']}"
        )
        for action in ("ondelete", "onupdate"):
            if action in foreign_key:
                line += f" {action} {foreign_key[action]}"
        lines.append(line)
    for name, index in table_facts["indexes"].items():
        kind = "unique index" if index["unique"] else "index"
        lines.append(f"{kind} {name} {_columns(index['columns'])}")
    lines.extend(f"unique {_columns(columns)}" for columns in table_facts["unique"])
    return lines


def _columns(names: list[str]) -> str:
    return f"({', '.join(names)})"


def report(problems: list[str]) -> str:
    """The message of a failed comparison."""
    return "\n".join(
        [f"The schema differs from tests/{SNAPSHOT.name}:"]
        + [f"  {problem}" for problem in problems]
        + [
            "If a model change is intended, regenerate the snapshot with "
            "`uv run python -m tests.schema_snapshot`, commit it, and give "
            "existing databases a way to migrate."
        ]
    )


def load() -> Schema:
    """Read the committed snapshot."""
    with SNAPSHOT.open(encoding="utf-8") as snapshot:
        return yaml.safe_load(snapshot)


def write(schema: Schema) -> None:
    """Write the snapshot, one line per column."""
    with SNAPSHOT.open("w", encoding="utf-8") as snapshot:
        yaml.safe_dump(
            schema, snapshot, default_flow_style=None, sort_keys=False, width=1000
        )


if __name__ == "__main__":
    write(model_schema())
    print(f"Wrote {SNAPSHOT}")
