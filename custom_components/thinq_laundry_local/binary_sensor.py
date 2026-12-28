"""Whether a machine is connected, and the washer's door."""

from __future__ import annotations

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import LaundryConfigEntry
from .entity import LaundryEntity, add_for_each_machine
from .laundry import Machine


async def async_setup_entry(
    hass: HomeAssistant, entry: LaundryConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Add the sensors."""

    def make(machine: Machine) -> list[LaundryEntity]:
        door = [] if machine.model.door_at is None else [Door(machine)]
        return [Connected(machine), *door]

    add_for_each_machine(hass, entry, async_add_entities, make)


class Connected(LaundryEntity, BinarySensorEntity):
    """On while the machine is connected."""

    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, machine: Machine) -> None:
        super().__init__(machine, "connected")

    @property
    def available(self) -> bool:
        """Always known."""
        return True

    @property
    def is_on(self) -> bool:
        """Whether it is connected."""
        return self.machine.connected


class Door(LaundryEntity, BinarySensorEntity):
    """On while the washer's door is open."""

    _attr_device_class = BinarySensorDeviceClass.DOOR

    def __init__(self, machine: Machine) -> None:
        super().__init__(machine, "door")

    @property
    def is_on(self) -> bool | None:
        """Whether it is open."""
        return None if self.machine.status is None else self.machine.status.door_open
