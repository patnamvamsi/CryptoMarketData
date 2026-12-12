"""Kafka outages at startup must not stop the service (2026-12-10: host reboot, Kafka late,
import of main failed with NoBrokersAvailable and no candles were stored for two days)."""
from kafka.errors import NoBrokersAvailable

from app.kafka import kafka_utils as k


def test_retries_until_broker_appears(monkeypatch):
    calls = []

    def create(servers, topic):
        calls.append(topic)
        if len(calls) < 3:
            raise NoBrokersAvailable()
    monkeypatch.setattr(k, "create_topic", create)
    sleeps = []
    assert k._create_topic_with_retry("t", attempts=5, delay=1.0, sleep=sleeps.append) is True
    assert len(calls) == 3 and sleeps == [1.0, 1.0]


def test_gives_up_without_raising(monkeypatch):
    def create(servers, topic):
        raise NoBrokersAvailable()
    monkeypatch.setattr(k, "create_topic", create)
    monkeypatch.setattr(k, "STREAM_MARKET_DATA_KAFKA", True)
    monkeypatch.setattr(k, "KAFKA_TOPICS", ["a", "b"])
    monkeypatch.setattr(k, "KAFKA_STARTUP_ATTEMPTS", 2)
    monkeypatch.setattr(k, "KAFKA_STARTUP_DELAY_S", 0.0)
    assert k.initilaise_topics() is False


def test_producer_or_none(monkeypatch):
    def boom():
        raise NoBrokersAvailable()
    monkeypatch.setattr(k, "get_kafka_producer", boom)
    assert k.get_kafka_producer_or_none() is None
