"""Small data types shared between the API client and the platforms."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(slots=True)
class SupportedEvent:
    """A detection the camera offers on one channel or alarm input."""

    id: str
    channel_id: int
    io_port_id: int = 0
    # Off in the camera's "Notify Surveillance Center" linkage.
    disabled: bool = False
    # Filled in by binary_sensor when the entity is built.
    unique_id: str | None = None


@dataclass(frozen=True, slots=True)
class ExclusiveConflict:
    """Another detection that blocks turning one on (System/mutexFunction)."""

    event_id: str
    channels: tuple[int, ...] = ()
