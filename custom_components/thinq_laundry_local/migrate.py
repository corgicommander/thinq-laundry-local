"""The move from Home Assistant's lg_thinq integration, which goes through LG's cloud, and the way back.

Our entities take over the entity ids of the cloud ones, with the name, icon, area, labels and so on that somebody gave
them. The names and values are the same, so automations, dashboards and the history simply go on. The cloud integration's
device is only disabled, never deleted, and everything needed to go back is stored before anything is changed.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

from homeassistant.components import automation, script
from homeassistant.const import ATTR_ENTITY_ID, SERVICE_TURN_OFF, SERVICE_TURN_ON, STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .const import CLOUD_DOMAIN, DOMAIN
from .laundry import Laundry, Machine

_LOGGER = logging.getLogger(__name__)

# What both integrations have, by domain and translation key. Our keys are the cloud integration's.
SHARED = {
    ("sensor", "current_state"), ("sensor", "remain"), ("sensor", "total"), ("event", "notification"), ("event", "error"),
}
PATIENCE = 15  # seconds for the cloud entities to go


@dataclass
class Plan:
    """What a move would do."""

    machine: Machine
    cloud: dr.DeviceEntry
    pairs: dict[str, str] = field(default_factory=dict)  # the cloud entity's id, and ours
    left: list[str] = field(default_factory=list)  # cloud entities without a local counterpart
    follow: list[str] = field(default_factory=list)  # automations and scripts that simply go on
    look_at: list[str] = field(default_factory=list)  # those that use the device, or an entity that goes


def find_cloud_device(hass: HomeAssistant, machine: Machine) -> dr.DeviceEntry | None:
    """The same machine in the cloud integration: the one device of this model."""
    devices = dr.async_get(hass)
    found = [
        device
        for entry in hass.config_entries.async_entries(CLOUD_DOMAIN)
        for device in dr.async_entries_for_config_entry(devices, entry.entry_id)
        if (device.model or "").split(" ")[0] == machine.model.id
    ]
    return found[0] if len(found) == 1 else None


def make_plan(hass: HomeAssistant, laundry: Laundry, machine: Machine) -> Plan | None:
    """What there is to move; None if there is nothing, or it was moved before."""
    if machine.did in laundry.moves or (cloud := find_cloud_device(hass, machine)) is None:
        return None
    registry = er.async_get(hass)
    plan = Plan(machine, cloud)
    for old in er.async_entries_for_device(registry, cloud.id, include_disabled_entities=True):
        ours = None
        if (old.domain, old.translation_key) in SHARED:
            ours = registry.async_get_entity_id(old.domain, DOMAIN, f"{machine.did}_{old.translation_key}")
        if ours is not None and old.disabled_by is None:
            plan.pairs[old.entity_id] = ours
        else:
            plan.left.append(old.entity_id)
    if not plan.pairs:
        return None
    follow, look_at = set(), set()
    for users_of_entity, users_of_device in (
        (automation.automations_with_entity, automation.automations_with_device),
        (script.scripts_with_entity, script.scripts_with_device),
    ):
        for old_id in plan.pairs:
            follow.update(users_of_entity(hass, old_id))
        for old_id in plan.left:
            look_at.update(users_of_entity(hass, old_id))
        look_at.update(users_of_device(hass, cloud.id))
    plan.follow, plan.look_at, plan.left = sorted(follow - look_at), sorted(look_at), sorted(plan.left)
    return plan


async def move(hass: HomeAssistant, laundry: Laundry, plan: Plan) -> None:
    """Take over. If something goes wrong halfway, it is put back."""
    devices, registry = dr.async_get(hass), er.async_get(hass)
    did = plan.machine.did
    ours = devices.async_get_device_by_identifier((DOMAIN, did), laundry.entry.entry_id)
    if ours is None or plan.machine.status is None:
        raise HomeAssistantError("The machine hasn't reported anything yet")
    laundry.moves[did] = {
        "cloud_device": plan.cloud.id,
        "cloud_entry": plan.cloud.config_entry_id,
        "device": {"area_id": ours.area_id, "name_by_user": ours.name_by_user},
        "entities": [
            {
                "domain": old.domain,
                "unique_id": old.unique_id,
                "cloud": old_id,
                "ours": our_id,
                "our_unique_id": registry.entities[our_id].unique_id,
            }
            for old_id, our_id in plan.pairs.items()
            if (old := registry.async_get(old_id)) is not None
        ],
    }
    await laundry.save()
    async with _paused(hass, list(plan.pairs)):
        try:
            await _take_over(hass, plan, ours)
        except Exception:
            _LOGGER.exception("The move failed; putting everything back")
            await _give_back(hass, laundry, did)
            raise


async def _take_over(hass: HomeAssistant, plan: Plan, ours: dr.DeviceEntry) -> None:
    devices, registry = dr.async_get(hass), er.async_get(hass)
    cloud = plan.cloud
    before = {old_id: registry.entities[old_id] for old_id in plan.pairs}
    devices.async_update_device(cloud.id, disabled_by=dr.DeviceEntryDisabler.USER)
    await _gone(hass, before)
    devices.async_update_device(
        ours.id, area_id=ours.area_id or cloud.area_id, name_by_user=ours.name_by_user or cloud.name_by_user,
        labels=ours.labels | cloud.labels,
    )
    for old_id, our_id in plan.pairs.items():
        old = before[old_id]
        registry.async_remove(old_id)
        registry.async_update_entity(
            our_id, new_entity_id=old_id, name=old.name, icon=old.icon, area_id=old.area_id, labels=old.labels,
            aliases=old.aliases, categories=old.categories, hidden_by=old.hidden_by,
        )
        for domain, options in old.options.items():  # such as which voice assistants may know it
            if not domain.endswith(".private"):
                registry.async_update_entity_options(old_id, domain, options)


async def go_back(hass: HomeAssistant, laundry: Laundry, did: str) -> None:
    """Give the entity ids back and switch the cloud integration's device on again."""
    entities = [entity["cloud"] for entity in laundry.moves[did]["entities"]]
    async with _paused(hass, entities):
        await _give_back(hass, laundry, did)


async def _give_back(hass: HomeAssistant, laundry: Laundry, did: str) -> None:
    devices, registry = dr.async_get(hass), er.async_get(hass)
    record: dict[str, Any] = laundry.moves[did]
    for entity in record["entities"]:
        now = registry.async_get_entity_id(entity["domain"], DOMAIN, entity["our_unique_id"])
        if now is not None and now == entity["cloud"]:
            free = entity["ours"]
            if registry.async_get(free) or hass.states.get(free):
                free = registry.async_generate_entity_id(entity["domain"], f"{entity['cloud'].split('.')[1]}_local")
            registry.async_update_entity(now, new_entity_id=free)
    if (ours := devices.async_get_device_by_identifier((DOMAIN, did), laundry.entry.entry_id)) is not None:
        devices.async_update_device(ours.id, **record["device"])
    await _gone(hass, [entity["cloud"] for entity in record["entities"]])
    if devices.async_get(record["cloud_device"]) is not None:
        devices.async_update_device(record["cloud_device"], disabled_by=None)
    if hass.config_entries.async_get_entry(record["cloud_entry"]) is not None:
        # It adds its entities again, under the ids they had.
        await hass.config_entries.async_reload(record["cloud_entry"])
        for entity in record["entities"]:
            now = registry.async_get_entity_id(entity["domain"], CLOUD_DOMAIN, entity["unique_id"])
            if now is not None and now != entity["cloud"] and registry.async_get(entity["cloud"]) is None:
                registry.async_update_entity(now, new_entity_id=entity["cloud"])
    del laundry.moves[did]
    await laundry.save()


async def _gone(hass: HomeAssistant, entity_ids: Any) -> None:
    """Wait until these ids are free."""
    try:
        async with asyncio.timeout(PATIENCE):
            while any(hass.states.get(entity_id) for entity_id in entity_ids):
                await asyncio.sleep(0.05)
    except TimeoutError as err:
        raise HomeAssistantError("The old entities didn't go away") from err


@asynccontextmanager
async def _paused(hass: HomeAssistant, entity_ids: list[str]) -> AsyncIterator[None]:
    """Keep the automations that use these entities still. An entity that takes over an id looks like a change to them."""
    using = {user for entity_id in entity_ids for user in automation.automations_with_entity(hass, entity_id)}
    active = [user for user in sorted(using) if hass.states.is_state(user, STATE_ON)]

    async def switch(service: str) -> None:
        if active:
            await hass.services.async_call(automation.DOMAIN, service, {ATTR_ENTITY_ID: active}, blocking=True)

    await switch(SERVICE_TURN_OFF)
    try:
        yield
        await asyncio.sleep(1)  # let the changes pass
    finally:
        await switch(SERVICE_TURN_ON)
