"""What the entities share."""

from __future__ import annotations

from collections.abc import Callable, Iterable

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import LaundryConfigEntry
from .const import DOMAIN
from .laundry import NEW_MACHINE, Machine


class LaundryEntity(Entity):
    """An entity that is told when its machine says something."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, machine: Machine, key: str) -> None:
        self.machine = machine
        self._attr_translation_key = key
        self._attr_unique_id = f"{machine.did}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, machine.did)},
            manufacturer="LG",
            model=machine.model.name,
            model_id=machine.model.id,
            name=machine.model.kind.capitalize(),
        )

    @property
    def available(self) -> bool:
        """Whether what is shown is still true."""
        return self.machine.online

    async def async_added_to_hass(self) -> None:
        """Start listening."""
        self.async_on_remove(self.machine.listen(self.heard))

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Nothing here depends on the entity id, so it can change without the entity being made again."""

    @callback
    def heard(self, news: str | None) -> None:
        """The machine said something."""
        self.async_write_ha_state()


@callback
def add_for_each_machine(
    hass: HomeAssistant,
    entry: LaundryConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
    make: Callable[[Machine], Iterable[Entity]],
) -> None:
    """Add the entities of the machines there are, and of those that come."""

    @callback
    def add(machine: Machine) -> None:
        async_add_entities(make(machine))

    for machine in entry.runtime_data.machines.values():
        add(machine)
    entry.async_on_unload(async_dispatcher_connect(hass, NEW_MACHINE, add))
