"""
Kafka Consumer for ETL trigger events
Consumes events from Kafka topics and triggers ETL jobs
"""

import json
import logging
from typing import Callable, Dict, Optional
from kafka import KafkaConsumer
from kafka.errors import KafkaConnectionError, KafkaError, NoBrokersAvailable
from kafka.structs import OffsetAndMetadata
import os
import threading

from app.monitoring.metrics import DatasetManagerMetrics
from app.utils.retry import with_retry

logger = logging.getLogger(__name__)


class KafkaEventConsumer:
    """Consumes one or more topics, routing each message to its topic's handler.

    Register handlers with the subscribe_to_* methods, then call run():

        consumer = KafkaEventConsumer()
        consumer.subscribe_to_uploads(on_upload)
        consumer.subscribe_to_etl_triggers(on_trigger)
        consumer.run()  # blocks until stop() is called from another thread

    Delivery is at-least-once: an offset is committed only after its handler
    returns. If a handler raises, the same message is delivered again, so
    handlers must tolerate repeats. A message that always fails holds back the
    rest of its partition.
    """

    # Pause before redelivering a message whose handler failed
    _FAILURE_DELAY_SECONDS = 1.0

    def __init__(
        self,
        bootstrap_servers: Optional[str] = None,
        group_id: str = "dataset-manager-etl",
        topic_prefix: str = "dataset-manager",
    ):
        self.bootstrap_servers = bootstrap_servers or os.getenv(
            "KAFKA_BOOTSTRAP_SERVERS", "localhost:9092"
        )
        self.group_id = group_id
        self.topic_prefix = topic_prefix
        self.consumer = None
        self._handlers: Dict[str, Callable] = {}
        self._stop_requested = threading.Event()
        self._connect()

    def _connect(self):
        """Establish Kafka connection"""
        try:
            self.consumer = with_retry(
                lambda: KafkaConsumer(
                    bootstrap_servers=self.bootstrap_servers.split(","),
                    group_id=self.group_id,
                    auto_offset_reset="earliest",
                    enable_auto_commit=False,
                    max_poll_records=100,
                ),
                max_total_wait=15,
                retry_on=(NoBrokersAvailable, KafkaConnectionError),
                description=f"Connecting to Kafka at {self.bootstrap_servers}",
            )
            logger.info(f"Connected to Kafka: {self.bootstrap_servers}")
        except Exception as e:
            logger.error(f"Failed to connect to Kafka: {str(e)}")
            raise

    def subscribe_to_uploads(self, callback: Callable):
        """Register the handler for dataset upload events"""
        self._register("dataset.uploads", callback)

    def subscribe_to_etl_triggers(self, callback: Callable):
        """Register the handler for ETL trigger events"""
        self._register("etl.triggers", callback)

    def subscribe_to_audit_events(self, callback: Callable):
        """Register the handler for audit events"""
        self._register("audit", callback)

    def _register(self, topic_suffix: str, callback: Callable):
        self._handlers[f"{self.topic_prefix}.{topic_suffix}"] = callback

    def run(self):
        """Consume every registered topic until stop() is called"""
        if not self._handlers:
            raise ValueError("Register at least one handler before calling run()")

        topics = sorted(self._handlers)
        try:
            self.consumer.subscribe(topics)
            logger.info(f"Consumer started on topics: {', '.join(topics)}")

            while not self._stop_requested.is_set():
                batches = self.consumer.poll(timeout_ms=1000)
                for partition, messages in batches.items():
                    self._process_partition(partition, messages)
        except KafkaError as e:
            logger.error(f"Kafka consumer error: {str(e)}")
            raise
        finally:
            # Offsets are only ever committed after a handler succeeds
            self.consumer.close(autocommit=False)
            logger.info("Consumer stopped")

    def _process_partition(self, partition, messages):
        """Handle messages in order, stopping at the first failure"""
        for message in messages:
            if self._stop_requested.is_set():
                return

            where = f"{message.topic}[{message.partition}] offset {message.offset}"
            try:
                event = json.loads(message.value.decode("utf-8"))
            except (AttributeError, ValueError) as e:
                # Redelivery can't fix a malformed message, so skip it
                logger.error(f"Skipping undecodable message at {where}: {e}")
                self._commit(partition, message.offset)
                continue

            try:
                self._handlers[message.topic](event)
            except Exception as e:
                logger.error(
                    f"Handler failed at {where}, will redeliver: {e}", exc_info=True
                )
                # Rewind, otherwise the next poll moves past this message
                self.consumer.seek(partition, message.offset)
                self._stop_requested.wait(self._FAILURE_DELAY_SECONDS)
                return

            DatasetManagerMetrics.kafka_messages_consumed_total.labels(
                topic=message.topic
            ).inc()
            self._commit(partition, message.offset)
            self._record_lag(partition, message.offset)

    def _commit(self, partition, offset: int):
        try:
            # The committed offset is the next one to read
            self.consumer.commit({partition: OffsetAndMetadata(offset + 1, "", -1)})
        except KafkaError as e:
            # e.g. the group rebalanced; the message will be delivered again
            logger.warning(f"Could not commit offset {offset} for {partition}: {e}")

    def _record_lag(self, partition, offset: int):
        # The end of the partition as of the last fetch; None before the first
        end = self.consumer.highwater(partition)
        if isinstance(end, int):
            DatasetManagerMetrics.kafka_consumer_lag.labels(
                consumer_group=self.group_id,
                topic=partition.topic,
                partition=str(partition.partition),
            ).set(max(0, end - offset - 1))

    def stop(self):
        """Ask run() to return. Safe to call from another thread."""
        self._stop_requested.set()


def create_upload_event_handler(airflow_client: Optional[object] = None) -> Callable:
    """Create handler for dataset upload events"""

    def handle_upload_event(event: dict):
        dataset_id = event.get("dataset_id")
        dataset_name = event.get("dataset_name")
        file_format = event.get("file_format")

        logger.info(f"Processing upload event for {dataset_name} ({dataset_id})")

        if airflow_client:
            # Trigger Airflow DAG
            job_id = airflow_client.trigger_dag(
                dag_id="dataset_etl_pipeline",
                conf={
                    "dataset_id": dataset_id,
                    "dataset_name": dataset_name,
                    "file_format": file_format,
                    "validation_rules": {},
                },
            )
            logger.info(f"Triggered Airflow DAG: {job_id}")

    return handle_upload_event


def create_etl_trigger_handler(workflow_executor: Optional[object] = None) -> Callable:
    """Create handler for ETL trigger events"""

    def handle_etl_trigger(event: dict):
        dataset_id = event.get("dataset_id")
        job_id = event.get("job_id")
        stage = event.get("stage")

        logger.info(f"Processing ETL trigger for {dataset_id}, stage: {stage}")

        if workflow_executor:
            workflow_executor.execute_stage(
                job_id=job_id, dataset_id=dataset_id, stage=stage
            )

    return handle_etl_trigger
