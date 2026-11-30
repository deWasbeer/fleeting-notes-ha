"""Base entity for Fleeting Notes."""

from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONF_SERVER_URL, DOMAIN
from .coordinator import FleetingNotesCoordinator


class FleetingNotesEntity(CoordinatorEntity[FleetingNotesCoordinator]):
    """Common device info; entities stay available from the local copy."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: FleetingNotesCoordinator, key: str) -> None:
        super().__init__(coordinator)
        entry = coordinator.config_entry
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="Fleeting Notes",
            manufacturer="Fleeting Notes",
            model="Connector (Home Assistant)",
            entry_type=DeviceEntryType.SERVICE,
            configuration_url=f"{entry.data[CONF_SERVER_URL]}/app/",
        )

    @property
    def available(self) -> bool:
        """Notes are stored locally, so entities are available even offline."""
        return True
