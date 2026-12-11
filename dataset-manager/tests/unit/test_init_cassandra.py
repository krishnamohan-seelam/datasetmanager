"""
Schema initialization: quiet when already applied, loud on real errors.
"""

from collections import namedtuple
from unittest.mock import MagicMock

import pytest

from scripts import init_cassandra

Column = namedtuple("Column", "column_name")
ALL_COLUMNS = set(init_cassandra.ADDED_DATASET_COLUMNS)


class FakeDb:
    def __init__(self, columns, fail_on=None):
        self.columns = set(columns)
        self.fail_on = fail_on
        self.alters = []

    def execute(self, query, parameters=None):
        if self.fail_on and self.fail_on in query:
            raise RuntimeError("no permission")
        if "system_schema.columns" in query:
            return [Column(name) for name in self.columns]
        if query.startswith("ALTER TABLE"):
            column = query.split(" ADD ")[1].split()[0]
            self.alters.append(column)
            self.columns.add(column)
        return MagicMock()


def run(monkeypatch, db):
    monkeypatch.setattr(init_cassandra, "get_cassandra_client", lambda: db)
    init_cassandra.initialize_schema()


def test_nothing_is_altered_when_every_column_exists(monkeypatch):
    db = FakeDb(ALL_COLUMNS)
    run(monkeypatch, db)
    assert db.alters == []


def test_only_missing_columns_are_added(monkeypatch):
    db = FakeDb(ALL_COLUMNS - {"status", "total_batches"})
    run(monkeypatch, db)
    assert sorted(db.alters) == ["status", "total_batches"]


@pytest.mark.parametrize("failing", ["CREATE TABLE", "CREATE INDEX", "ALTER TABLE"])
def test_a_failed_statement_stops_initialization(monkeypatch, failing):
    db = FakeDb(ALL_COLUMNS - {"status"}, fail_on=failing)
    with pytest.raises(RuntimeError):
        run(monkeypatch, db)


def test_column_added_by_another_process_is_not_an_error(monkeypatch):
    db = FakeDb(ALL_COLUMNS - {"status"})
    original = db.execute

    def execute(query, parameters=None):
        if query.startswith("ALTER TABLE"):
            db.columns.add("status")
            raise RuntimeError("column already exists")
        return original(query, parameters)

    db.execute = execute
    run(monkeypatch, db)
