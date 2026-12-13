"""Host-owned identity of a shared physical world, independent of task IDs."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from hashlib import sha256
import json
import logging
from typing import Any, Mapping


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class WorldMemoryScope:
    environment_id: str
    map_id: str
    map_revision: str
    frame_id: str
    access_group: str

    def __post_init__(self) -> None:
        for name, value in asdict(self).items():
            if not isinstance(value, str) or not value.strip() or len(value) > 256:
                raise ValueError(f"world_memory.{name} must contain 1-256 characters.")
            if value != value.strip():
                raise ValueError(f"world_memory.{name} must not have surrounding whitespace.")

    def to_dict(self) -> dict[str, str]:
        return asdict(self)

    @property
    def key(self) -> str:
        encoded = json.dumps(self.to_dict(), sort_keys=True).encode("utf-8")
        return "world-" + sha256(encoded).hexdigest()

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> WorldMemoryScope:
        fields = {"environment_id", "map_id", "map_revision", "frame_id", "access_group"}
        if not isinstance(value, Mapping) or set(value) != fields:
            raise ValueError("World scope requires environment_id, map_id, map_revision, frame_id, and access_group.")
        return cls(**dict(value))

    @classmethod
    def from_config(cls, value: Any) -> WorldMemoryScope | None:
        """A complete identity enables sharing unless explicitly disabled.

        Absent identity remains compatible with legacy deployments. The
        runtime startup boundary must report that degraded mode via
        ``report_world_memory_status``; it must never invent an identity.
        """
        if value is None or value == {}:
            return None
        if not isinstance(value, dict):
            raise ValueError("[world_memory] must be a TOML table.")
        data = dict(value)
        enabled = data.pop("enabled", True)
        if not isinstance(enabled, bool):
            raise ValueError("world_memory.enabled must be a boolean.")
        if not enabled:
            return None
        return cls.from_dict(data)


def report_world_memory_status(
    scope: WorldMemoryScope | None, *, component: str,
) -> None:
    """Make missing/explicitly disabled world memory visible once per startup."""
    if scope is None:
        logger.warning(
            "%s: shared-world memory is unavailable: environment identity is "
            "missing or world_memory.enabled=false. Memory remains task-local; "
            "new events will not have a world scope and will not automatically "
            "be shared after later configuration. Configure environment_id, "
            "map_id, map_revision, frame_id, and access_group in [world_memory]; "
            "a complete identity enables sharing by default. Use enabled=false "
            "only for diagnostics or control experiments.",
            component,
        )
    else:
        logger.info("%s: shared-world entity memory is enabled.", component)
