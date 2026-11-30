"""Sensors for Fleeting Notes."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import FleetingNotesConfigEntry, FleetingNotesCoordinator
from .entity import FleetingNotesEntity

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: FleetingNotesConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up sensors."""
    coordinator = entry.runtime_data
    async_add_entities(
        [NoteCountSensor(coordinator), LastSyncSensor(coordinator)]
    )


class NoteCountSensor(FleetingNotesEntity, SensorEntity):
    """Number of notes stored in Home Assistant."""

    _attr_translation_key = "count"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "notes"
    _attr_icon = "mdi:note-multiple-outline"

    def __init__(self, coordinator: FleetingNotesCoordinator) -> None:
        super().__init__(coordinator, "count")

    @property
    def native_value(self) -> int:
        return len(self.coordinator.visible_notes)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        notes = self.coordinator.visible_notes
        return {
            "push": sum(1 for n in notes if n.get("mode") == "push"),
            "sync": sum(1 for n in notes if n.get("mode") == "sync"),
            "pinned": sum(1 for n in notes if n.get("pinned")),
            "voice": sum(1 for n in notes if n.get("type") == "voice"),
            "pending_upload": len(self.coordinator.outbox),
            "awaiting_delivery": len(self.coordinator.sent),
        }


class LastSyncSensor(FleetingNotesEntity, SensorEntity):
    """Time of the last successful sync."""

    _attr_translation_key = "last_sync"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: FleetingNotesCoordinator) -> None:
        super().__init__(coordinator, "last_sync")

    @property
    def native_value(self) -> datetime | None:
        return self.coordinator.last_sync
