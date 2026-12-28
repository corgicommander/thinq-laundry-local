"""Status, times and course. Names and values are those of the lg_thinq integration where it has them."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorEntityDescription
from homeassistant.const import UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import LaundryConfigEntry
from .entity import LaundryEntity, add_for_each_machine
from .laundry import Machine
from .protocol import Model, Status


@dataclass(frozen=True, kw_only=True)
class Description(SensorEntityDescription):
    """A sensor, and how to get its value."""

    value: Callable[[Machine, Status], str | int | datetime | None]
    choices: Callable[[Model], set[str]] | None = None


SENSORS = (
    Description(
        key="current_state", device_class=SensorDeviceClass.ENUM,
        value=lambda _, status: status.state, choices=lambda model: set(model.states.values()),
    ),
    Description(key="remain", device_class=SensorDeviceClass.TIMESTAMP, value=lambda machine, _: machine.finish),
    Description(
        key="total", device_class=SensorDeviceClass.DURATION, native_unit_of_measurement=UnitOfTime.MINUTES,
        value=lambda machine, status: status.total if machine.cycle.loaded else None,
    ),
    Description(
        key="course", device_class=SensorDeviceClass.ENUM,
        value=lambda _, status: status.course, choices=lambda model: set(model.courses.values()),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant, entry: LaundryConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Add the sensors."""
    add_for_each_machine(
        hass, entry, async_add_entities, lambda machine: [Sensor(machine, description) for description in SENSORS]
    )


class Sensor(LaundryEntity, SensorEntity):
    """One value from the status."""

    entity_description: Description

    def __init__(self, machine: Machine, description: Description) -> None:
        super().__init__(machine, description.key)
        self.entity_description = description
        if description.choices is not None:
            self._attr_options = sorted(description.choices(machine.model))

    @property
    def native_value(self) -> str | int | datetime | None:
        """The value now."""
        status = self.machine.status
        return None if status is None else self.entity_description.value(self.machine, status)
