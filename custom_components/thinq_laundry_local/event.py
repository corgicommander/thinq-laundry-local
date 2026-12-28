"""The events: a load is done, or something went wrong. Named as in the lg_thinq integration."""

from __future__ import annotations

from homeassistant.components.event import EventEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import LaundryConfigEntry
from .cycle import FAILED, FINISHED
from .entity import LaundryEntity, add_for_each_machine
from .laundry import Machine
from .protocol import DRYER, WASHER

EVENTS = {
    WASHER: {FINISHED: "washing_is_complete", FAILED: "error_during_washing"},
    DRYER: {FINISHED: "drying_is_complete", FAILED: "drying_failed"},
}


async def async_setup_entry(
    hass: HomeAssistant, entry: LaundryConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Add the events."""

    def make(machine: Machine) -> list[LaundryEntity]:
        return [Notification(machine)] + ([Error(machine)] if machine.model.errors else [])

    add_for_each_machine(hass, entry, async_add_entities, make)


class _Event(LaundryEntity, EventEntity):
    @property
    def available(self) -> bool:
        """Always, or the last event would look like a new one to an automation each time the connection comes back."""
        return True


class Notification(_Event):
    """A load is finished, or was stopped by an error."""

    def __init__(self, machine: Machine) -> None:
        super().__init__(machine, "notification")
        self._types = EVENTS[machine.model.kind]
        self._attr_event_types = list(self._types.values())

    @callback
    def heard(self, news: str | None) -> None:
        """The machine said something."""
        if news is not None:
            self._trigger_event(self._types[news])
            self.async_write_ha_state()


class Error(_Event):
    """What the dryer's display shows when something is wrong."""

    def __init__(self, machine: Machine) -> None:
        super().__init__(machine, "error")
        assert machine.model.errors
        self._attr_event_types = sorted({name for _code, name in machine.model.errors.values()} | {"error"})
        self._before: tuple[str, str] | None = None

    @callback
    def heard(self, news: str | None) -> None:
        """The machine said something."""
        error = self.machine.status.error if self.machine.status else None
        if error is not None and error != self._before:
            self._trigger_event(error[1], {"code": error[0]})
            self.async_write_ha_state()
        self._before = error
