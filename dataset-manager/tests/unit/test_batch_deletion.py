"""
Deleting a batch must come out of the dataset's totals. No Cassandra needed.
"""

from datetime import datetime
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from app.core.exceptions import DatabaseException
from app.services.batch_service import BatchService
from app.services.dataset_service import DatasetService


def make_service(row_count=500, batch_rows=200, remaining=1):
    service = DatasetService.__new__(DatasetService)
    service.keyspace = "ks"
    service.cache = MagicMock()
    service.db = MagicMock()
    service.db.execute.return_value.was_applied = True
    service.get_dataset = MagicMock(return_value={"row_count": row_count})

    batches = service.batch_service = MagicMock()
    batches.get_batch.return_value = {"row_count": batch_rows}
    batches.delete_batch.return_value = True
    batches.count_batches.return_value = remaining
    batches.get_latest_batch.return_value = (
        {"batch_id": "older", "batch_date": datetime(2026, 1, 1)} if remaining else None
    )
    return service


def written_totals(service):
    """The parameters of the last totals update, by name"""
    names = (
        "row_count", "updated_at", "latest_batch_id", "latest_batch_date",
        "total_batches", "dataset_id", "expected_row_count",
    )
    return dict(zip(names, service.db.execute.call_args.args[1]))


def test_deleted_rows_and_batch_leave_the_totals():
    service = make_service(row_count=500, batch_rows=200, remaining=1)

    assert service.delete_batch(uuid4(), uuid4())

    totals = written_totals(service)
    assert totals["row_count"] == 300
    assert totals["total_batches"] == 1
    assert totals["latest_batch_id"] == "older"
    assert totals["expected_row_count"] == 500
    service.cache.invalidate_datasets_list.assert_called_once()


def test_deleting_the_last_batch_clears_the_latest_batch():
    service = make_service(row_count=200, batch_rows=200, remaining=0)

    service.delete_batch(uuid4(), uuid4())

    totals = written_totals(service)
    assert (totals["row_count"], totals["total_batches"]) == (0, 0)
    assert totals["latest_batch_id"] is None
    assert totals["latest_batch_date"] is None


def test_concurrent_change_is_retried_against_the_new_total():
    service = make_service(batch_rows=200)
    service.get_dataset.side_effect = [{"row_count": 500}, {"row_count": 600}]
    service.db.execute.side_effect = [
        MagicMock(was_applied=False),
        MagicMock(was_applied=True),
    ]

    service.delete_batch(uuid4(), uuid4())

    assert written_totals(service)["row_count"] == 400


def test_gives_up_if_the_totals_never_stop_changing():
    service = make_service()
    service.db.execute.return_value.was_applied = False

    with pytest.raises(DatabaseException):
        service.delete_batch(uuid4(), uuid4())


@pytest.mark.parametrize("found, deleted", [(None, True), ({"row_count": 5}, False)])
def test_totals_untouched_when_nothing_was_deleted(found, deleted):
    service = make_service()
    service.batch_service.get_batch.return_value = found
    service.batch_service.delete_batch.return_value = deleted

    assert service.delete_batch(uuid4(), uuid4()) is False
    service.db.execute.assert_not_called()


def test_batch_already_deleted_by_another_request_is_not_reported_deleted():
    service = BatchService(db=MagicMock())
    service.get_batch = MagicMock(return_value={"batch_date": datetime(2026, 1, 1)})
    service.db.execute.return_value.was_applied = False
    service._pagination_cache = MagicMock()

    assert service.delete_batch(uuid4(), uuid4()) is False
