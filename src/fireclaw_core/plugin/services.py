"""Manage explicitly lifecycle-enabled services, following OpenClaw's host shape."""

from __future__ import annotations

import logging
from typing import Any, Mapping

from fireclaw_plugin_sdk import GatewayServiceSpec

logger = logging.getLogger(__name__)


class GatewayPluginServices:
    def __init__(self, host: Any) -> None:
        self._services = tuple(
            (item.contribution_id, item.value)
            for item in (host.contributions("service") if host is not None else ())
            if isinstance(item.value, GatewayServiceSpec)
        )
        self._running: list[tuple[str, GatewayServiceSpec]] = []

    @property
    def accepts_events(self) -> bool:
        return any(service.on_robot_event is not None for _, service in self._running)

    def start(self) -> None:
        if self._running:
            return
        for name, service in self._services:
            try:
                service.start()
            except Exception:
                # A failed start may have allocated a subscriber. Release its
                # resources before continuing without this optional service.
                logger.exception("Plugin service start failed: %s", name)
                try:
                    service.stop()
                except Exception:
                    logger.exception("Plugin service cleanup failed: %s", name)
                continue
            self._running.append((name, service))

    def notify(self, event: Mapping[str, Any]) -> None:
        for name, service in tuple(self._running):
            if service.on_robot_event is not None:
                try:
                    service.on_robot_event(event)
                except Exception:
                    logger.exception("Plugin service event failed: %s", name)

    def stop(self) -> None:
        running, self._running = self._running, []
        for name, service in reversed(running):
            try:
                service.stop()
            except Exception:
                logger.exception("Plugin service stop failed: %s", name)
