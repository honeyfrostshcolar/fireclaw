"""Runtime-owned ROS subscriptions with nonblocking, freshness-checked reads.

The CLI discovery implementation remains useful for explicit diagnostics.
Live Gateways must not spawn a process or wait for messages on GET /state.
"""
from __future__ import annotations

from dataclasses import replace
import importlib
import math
import os
import threading
import time
import xmlrpc.client

from fireclaw_core.ros.ros1_sensor_discovery import Ros1SensorDiscovery
from fireclaw_core.sensors.discovery import (
    DEFAULT_SENSOR_MAPPING_RULES, DiscoveryFingerprint, SensorDiscoveryReport, SensorMappingRule,
    match_sensor_rule,
)
from fireclaw_core.sensors.health import SensorObservation


class _TimeoutTransport(xmlrpc.client.Transport):
    def __init__(self, timeout: float):
        super().__init__()
        self.timeout = timeout

    def make_connection(self, host):
        connection = super().make_connection(host)
        connection.timeout = self.timeout
        return connection


class Ros1SensorStream:
    def __init__(self, *, extra_rules: tuple[SensorMappingRule, ...] = (),
                 profile_fingerprint: DiscoveryFingerprint | None = None,
                 topic_namespace: str | None = None, timeout_seconds: float = 2.0,
                 interface_topics: tuple[str, ...] = ()):
        self.profile_fingerprint = profile_fingerprint
        self.topic_namespace = topic_namespace
        self._prefix = (topic_namespace or '').rstrip('/')
        defaults = tuple(replace(rule, topic_pattern=self._prefix + rule.topic_pattern)
                         for rule in DEFAULT_SENSOR_MAPPING_RULES) if self._prefix else DEFAULT_SENSOR_MAPPING_RULES
        self._rules = extra_rules + defaults
        self._rpc_timeout = min(1.0, max(.05, timeout_seconds))
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._rospy = None
        self._topics: dict[str, str] | None = None
        self._interface_topics = frozenset(interface_topics)
        self._interfaces: dict[str, object] = {}
        self._graph_at = 0.0
        self._graph_error = 'sensor stream has not started'
        self._subscriptions: dict[str, tuple[str, object, object]] = {}
        self._samples: dict[str, tuple[float, float | None, SensorObservation]] = {}
        self._discovery = Ros1SensorDiscovery(
            graph_provider=self, message_probe=self, extra_rules=extra_rules,
            profile_fingerprint=profile_fingerprint, topic_namespace=topic_namespace,
            timeout_seconds=0.0, cache_ttl_seconds=0.0,
        )

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                if self._stop.is_set():
                    raise RuntimeError('Previous ROS sensor stream is still stopping')
                return
            self._rospy = importlib.import_module('rospy')
            if not self._rospy.core.is_initialized():
                raise RuntimeError('ROS runtime must start before sensor subscriptions')
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, name='ros1-sensor-stream', daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            self._topics = None
            self._samples.clear()
            subscriptions = list(self._subscriptions.values())
            self._subscriptions.clear()
        if self._thread is not None:
            self._thread.join(timeout=self._rpc_timeout + 2.0)
        for _, _, subscriber in subscriptions:
            if subscriber is not None:
                subscriber.unregister()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self._refresh_graph()
            except Exception as exc:
                with self._lock:
                    self._topics = None
                    self._graph_error = str(exc)
            self._stop.wait(1.0)

    def _query_topics(self) -> dict[str, str]:
        uri = os.environ.get('ROS_MASTER_URI', 'http://localhost:11311')
        with xmlrpc.client.ServerProxy(uri, transport=_TimeoutTransport(self._rpc_timeout)) as master:
            code, reason, topics = master.getTopicTypes(self._rospy.get_name())
        if code != 1:
            raise RuntimeError(reason)
        return dict(topics)

    def _query_interfaces(self, topics: dict[str, str]) -> dict[str, object]:
        # getTopicTypes also lists subscriber-only topics. Keep direction and
        # producer identity for the bound interfaces in this background poll.
        uri = os.environ.get('ROS_MASTER_URI', 'http://localhost:11311')
        with xmlrpc.client.ServerProxy(uri, transport=_TimeoutTransport(self._rpc_timeout)) as master:
            code, reason, state = master.getSystemState(self._rospy.get_name())
        if code != 1:
            raise RuntimeError(reason)
        return {
            "publishers": {name: list(nodes) for name, nodes in state[0]
                           if name in self._interface_topics and nodes},
            "subscribers": {name: list(nodes) for name, nodes in state[1]
                            if name in self._interface_topics and nodes},
            "types": {name: kind for name, kind in topics.items() if name in self._interface_topics},
        }

    def _refresh_graph(self) -> None:
        topics = self._query_topics()
        interfaces = self._query_interfaces(topics) if self._interface_topics else {}
        wanted = {topic: kind for topic, kind in topics.items()
                  if (not self._prefix or topic.startswith(self._prefix + '/'))
                  and match_sensor_rule(topic, kind, self._rules) is not None}
        with self._lock:
            if self._stop.is_set():
                return
            removed = [self._subscriptions.pop(topic) for topic in list(self._subscriptions)
                       if topic not in wanted or self._subscriptions[topic][0] != wanted[topic]]
            for topic in list(self._samples):
                if topic not in self._subscriptions:
                    self._samples.pop(topic, None)
            self._topics = topics
            self._interfaces = interfaces
            self._graph_at = time.monotonic()
            self._graph_error = ''
        for _, _, subscriber in removed:
            if subscriber is not None:
                subscriber.unregister()
        message_types = importlib.import_module('roslib.message')
        for topic, kind in wanted.items():
            with self._lock:
                if self._stop.is_set():
                    return
                if topic in self._subscriptions:
                    continue
                token = object()
                # Reserve before Subscriber: a latched message can call back
                # synchronously during construction.
                self._subscriptions[topic] = (kind, token, None)
            try:
                message_class = message_types.get_message_class(kind)
                if message_class is None:
                    raise ValueError(f'ROS message type is unavailable: {kind}')
                subscriber = self._rospy.Subscriber(topic, message_class,
                    lambda message, name=topic, generation=token: self._receive(name, generation, message),
                    queue_size=1, buff_size=2**24)
            except Exception:
                with self._lock:
                    self._subscriptions.pop(topic, None)
                raise
            with self._lock:
                retain = not self._stop.is_set() and topic in self._subscriptions
                if retain:
                    self._subscriptions[topic] = (kind, token, subscriber)
            if not retain:
                subscriber.unregister()

    def _receive(self, topic: str, token: object, message: object) -> None:
        header = getattr(message, 'header', None)
        stamp = None
        if header is not None:
            try:
                stamp = float(header.stamp.to_sec())
                if not math.isfinite(stamp) or stamp <= 0:
                    return
            except (AttributeError, TypeError, ValueError):
                return
        ranges = getattr(message, 'ranges', None)
        numeric = getattr(message, 'data', None)
        payload_size = len(numeric) if isinstance(numeric, (bytes, bytearray, list, tuple, str)) else None
        observation = SensorObservation(
            observed=True, age_seconds=0.0, payload_size=payload_size,
            numeric_value=float(numeric) if isinstance(numeric, (int, float)) else None,
            finite_range_count=sum(math.isfinite(value) for value in ranges) if ranges is not None else None,
            frame_id=getattr(header, 'frame_id', None),
            details={"encoding": getattr(message, "encoding", None)},
        )
        with self._lock:
            subscription = self._subscriptions.get(topic)
            if self._stop.is_set() or subscription is None or subscription[1] is not token:
                return
            previous = self._samples.get(topic)
            # Replayed or out-of-order stamps cannot renew evidence, even when
            # ROS time is paused or has moved backwards.
            if stamp is not None and previous is not None and previous[1] is not None and stamp <= previous[1]:
                return
            self._samples[topic] = (time.monotonic(), stamp, observation)

    def topic_types(self) -> dict[str, str]:
        # discover() holds the same lock across graph and sample snapshots.
        if self._stop.is_set() or self._topics is None or time.monotonic() - self._graph_at > 3.0:
            raise RuntimeError(self._graph_error or 'ROS graph observation is stale')
        return dict(self._topics)

    def observe(self, topic: str, sensor: str, timeout_seconds: float) -> SensorObservation:
        sample = self._samples.get(topic)
        if sample is None:
            return SensorObservation(observed=False)
        received_at, stamp, observation = sample
        stamp_age = None
        if stamp is not None:
            stamp_age = float(self._rospy.Time.now().to_sec()) - stamp
            if not math.isfinite(stamp_age) or stamp_age < -.5:
                return SensorObservation(observed=False)
        return replace(observation, age_seconds=max(0.0, time.monotonic() - received_at),
                       timestamp_age_seconds=stamp_age)

    def discover(self) -> SensorDiscoveryReport:
        with self._lock:
            report = self._discovery.discover()
            if not self._interface_topics or report.runtime_fingerprint is None:
                return report
            return replace(report, interfaces=self._interfaces)
