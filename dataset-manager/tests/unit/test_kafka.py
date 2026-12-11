"""
Unit tests for the Kafka producer singleton and consumer. No broker needed —
the kafka-python classes are mocked.
"""

import json
import threading
import time
from collections import namedtuple
from unittest.mock import MagicMock, patch

import pytest
from kafka.errors import CommitFailedError, NoBrokersAvailable
from kafka.structs import TopicPartition

from app.integrations.kafka_consumer import KafkaEventConsumer
from app.integrations.kafka_producer import _KafkaEventProducer, get_kafka_producer

Message = namedtuple("Message", "topic partition offset value")

UPLOADS = "dataset-manager.dataset.uploads"
TRIGGERS = "dataset-manager.etl.triggers"


@pytest.fixture
def no_shared_producer():
    previous = _KafkaEventProducer._instance
    _KafkaEventProducer._instance = None
    yield
    _KafkaEventProducer._instance = previous


class TestProducerSingleton:
    def test_concurrent_first_calls_create_one_producer(self, no_shared_producer):
        def slow_connect(**kwargs):
            time.sleep(0.05)  # widen the race window
            return MagicMock()

        results = []
        with patch(
            "app.integrations.kafka_producer.KafkaProducer", side_effect=slow_connect
        ) as producer_cls:
            threads = [
                threading.Thread(target=lambda: results.append(get_kafka_producer()))
                for _ in range(10)
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

        assert producer_cls.call_count == 1
        assert len(results) == 10
        assert len(set(map(id, results))) == 1

    def test_connection_is_retried(self, no_shared_producer):
        with patch(
            "app.integrations.kafka_producer.KafkaProducer",
            side_effect=[NoBrokersAvailable(), MagicMock()],
        ) as producer_cls, patch("app.utils.retry.time.sleep"):
            get_kafka_producer()

        assert producer_cls.call_count == 2

    def test_close_allows_reconnect(self, no_shared_producer):
        with patch("app.integrations.kafka_producer.KafkaProducer"):
            first = get_kafka_producer()
            first.close()

            assert get_kafka_producer() is not first


@pytest.fixture
def consumer():
    with patch("app.integrations.kafka_consumer.KafkaConsumer"):
        instance = KafkaEventConsumer()
    instance._FAILURE_DELAY_SECONDS = 0
    return instance


def message(topic, offset, event):
    return Message(topic, 0, offset, json.dumps(event).encode())


def feed(consumer, *polls):
    """Return each batch from poll() in turn, then stop the consumer."""
    batches = list(polls)

    def poll(timeout_ms):
        if batches:
            return batches.pop(0)
        consumer.stop()
        return {}

    consumer.consumer.poll.side_effect = poll


def committed_offsets(consumer):
    return [
        (partition.topic, offset.offset)
        for call in consumer.consumer.commit.call_args_list
        for partition, offset in call.args[0].items()
    ]


class TestConsumer:
    def test_each_topic_goes_to_its_own_handler(self, consumer):
        uploads, triggers = MagicMock(), MagicMock()
        consumer.subscribe_to_uploads(uploads)
        consumer.subscribe_to_etl_triggers(triggers)
        feed(
            consumer,
            {
                TopicPartition(UPLOADS, 0): [message(UPLOADS, 0, {"id": "u"})],
                TopicPartition(TRIGGERS, 0): [message(TRIGGERS, 5, {"id": "t"})],
            },
        )

        consumer.run()

        consumer.consumer.subscribe.assert_called_once_with([UPLOADS, TRIGGERS])
        uploads.assert_called_once_with({"id": "u"})
        triggers.assert_called_once_with({"id": "t"})
        assert committed_offsets(consumer) == [(UPLOADS, 1), (TRIGGERS, 6)]

    def test_failed_message_is_not_committed_or_skipped(self, consumer):
        handler = MagicMock(side_effect=[None, RuntimeError("boom")])
        consumer.subscribe_to_uploads(handler)
        partition = TopicPartition(UPLOADS, 0)
        feed(consumer, {partition: [message(UPLOADS, i, {"i": i}) for i in range(3)]})

        consumer.run()

        # Offset 1 failed: only 0 is committed, 2 is not attempted yet
        assert handler.call_count == 2
        assert committed_offsets(consumer) == [(UPLOADS, 1)]
        consumer.consumer.seek.assert_called_once_with(partition, 1)

    def test_undecodable_message_is_skipped(self, consumer):
        handler = MagicMock()
        consumer.subscribe_to_uploads(handler)
        feed(
            consumer,
            {
                TopicPartition(UPLOADS, 0): [
                    Message(UPLOADS, 0, 0, b"not json"),
                    message(UPLOADS, 1, {"ok": True}),
                ]
            },
        )

        consumer.run()

        handler.assert_called_once_with({"ok": True})
        assert committed_offsets(consumer) == [(UPLOADS, 1), (UPLOADS, 2)]

    def test_commit_failure_does_not_stop_consumer(self, consumer):
        handler = MagicMock()
        consumer.subscribe_to_uploads(handler)
        consumer.consumer.commit.side_effect = CommitFailedError()
        feed(
            consumer,
            {TopicPartition(UPLOADS, 0): [message(UPLOADS, i, {}) for i in range(2)]},
        )

        consumer.run()

        assert handler.call_count == 2

    def test_run_without_handlers_is_an_error(self, consumer):
        with pytest.raises(ValueError):
            consumer.run()

    def test_close_never_auto_commits(self, consumer):
        consumer.subscribe_to_uploads(MagicMock())
        feed(consumer)

        consumer.run()

        consumer.consumer.close.assert_called_once_with(autocommit=False)
