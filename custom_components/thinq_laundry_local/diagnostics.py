"""Diagnostics: what happened lately, without ids or keys."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from homeassistant.core import HomeAssistant

from . import LaundryConfigEntry
from .const import CONF_PORT


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: LaundryConfigEntry) -> dict[str, Any]:
    """Return what helps to find a problem."""
    laundry = entry.runtime_data
    return {
        "port": entry.data[CONF_PORT],
        "new_machines_may_connect": laundry.adding,
        "lg_broker_asked_for": laundry.enroll.broker if laundry.enroll else None,
        "machines": [
            {
                "model": machine.model.id,
                "connected": machine.connected,
                "status": asdict(machine.status) if machine.status else None,
                "cycle": machine.cycle.as_dict(),
                "taken_over": machine.did in laundry.moves,
            }
            for machine in laundry.machines.values()
        ],
        "log": list(laundry.log),
    }
