"""ThinQ Laundry Local: an LG washer and dryer without LG's cloud."""

from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import Event, HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers.device_registry import DeviceEntry

from .const import CONF_PORT, DOMAIN
from .laundry import Laundry, storage

_LOGGER = logging.getLogger(__name__)
PLATFORMS = [Platform.BINARY_SENSOR, Platform.EVENT, Platform.SENSOR]

type LaundryConfigEntry = ConfigEntry[Laundry]


async def async_setup_entry(hass: HomeAssistant, entry: LaundryConfigEntry) -> None:
    """Start listening for the machines."""
    laundry = Laundry(hass, entry)
    await laundry.load()
    entry.runtime_data = laundry
    # The entities first: a machine may connect the moment the port is open.
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    try:
        await laundry.start()
    except OSError as err:
        await laundry.stop()
        await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
        raise ConfigEntryNotReady(f"Can't listen on port {entry.data[CONF_PORT]}: {err}") from err

    async def hang_up(_event: Event) -> None:
        await laundry.stop()

    entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, hang_up))


async def async_unload_entry(hass: HomeAssistant, entry: LaundryConfigEntry) -> None:
    """Stop listening."""
    await hass.config_entries.async_unload_platforms_or_raise(entry, PLATFORMS)
    await entry.runtime_data.stop()


async def async_remove_entry(hass: HomeAssistant, entry: LaundryConfigEntry) -> None:
    """Forget everything, the certificate authority included."""
    await storage(hass).async_remove()


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: LaundryConfigEntry, device: DeviceEntry
) -> bool:
    """Let a machine be removed. It can't connect again without being set up again."""
    for domain, did in device.identifiers:
        if domain == DOMAIN:
            await entry.runtime_data.forget(did)
    return True
