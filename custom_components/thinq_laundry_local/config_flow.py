"""Setting up: a port first, then a machine at a time, then the move from the cloud integration."""

from __future__ import annotations

import asyncio
import logging
import socket
from collections.abc import Mapping
from typing import Any

import probatio as vol
from homeassistant.components.network import async_get_source_ip
from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.selector import SelectOptionDict, SelectSelector, SelectSelectorConfig

from . import migrate
from .const import CONF_MACHINES, CONF_PORT, CONF_SERVER, DEFAULT_PORT, DOMAIN, SETUP_HOST, SETUP_MINUTES, SETUP_PORT
from .laundry import Laundry

_LOGGER = logging.getLogger(__name__)
CONF_MACHINE = "machine"


async def _name_problem(hass: HomeAssistant, name: str, address: str) -> str | None:
    """Whether the name leads to this Home Assistant, as an error key."""
    try:
        found = await hass.loop.getaddrinfo(name, None, family=socket.AF_INET)
    except OSError:
        return "name_unknown"
    return None if {where[4][0] for where in found} == {address} else "name_elsewhere"


class LaundryConfigFlow(ConfigFlow, domain=DOMAIN):
    """Add the integration."""

    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Ask for the port."""
        if user_input is not None:
            return self.async_create_entry(title="Laundry", data={CONF_PORT: user_input[CONF_PORT], CONF_MACHINES: {}})
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema({
                vol.Required(CONF_PORT, default=DEFAULT_PORT): vol.All(vol.Coerce(int), vol.Range(min=1024, max=65534))
            }),
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Everything about the machines is under Configure."""
        return LaundryOptionsFlow()


class LaundryOptionsFlow(OptionsFlow):
    """Add a machine, move from the cloud integration, go back."""

    _did: str | None = None
    _waiting: asyncio.Task[str | None] | None = None
    _working: asyncio.Task[None] | None = None

    @property
    def _laundry(self) -> Laundry:
        return self.config_entry.runtime_data

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """What to do."""
        if not hasattr(self.config_entry, "runtime_data"):
            return self.async_abort(reason="not_running")
        return self.async_show_menu(step_id="init", menu_options=["add", "move", "back"])

    # ---- a new machine

    async def async_step_add(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """There are two ways."""
        return self.async_show_menu(step_id="add", menu_options=["redirect", "wifi"])

    async def async_step_redirect(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """A machine that is on the Wi-Fi already, and whose traffic to LG the router sends to us."""
        if user_input is not None:
            await self._laundry.open_setup()
            return await self.async_step_wait()
        port = self.config_entry.data[CONF_PORT]
        return self.async_show_form(
            step_id="redirect", data_schema=vol.Schema({}),
            description_placeholders={
                "address": await async_get_source_ip(self.hass), "port": str(port), "enroll_port": str(port + 1),
                "minutes": str(SETUP_MINUTES),
            },
        )

    async def async_step_wifi(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """A machine in Wi-Fi setup mode. It needs a name for us that it can keep."""
        errors = {}
        address = await async_get_source_ip(self.hass)
        if user_input is not None:
            server = user_input[CONF_SERVER].strip().lower().rstrip(".")
            if "." not in server or server.replace(".", "").isdigit() or server.endswith(".local"):
                errors[CONF_SERVER] = "name_unsuitable"
            elif problem := await _name_problem(self.hass, server, address):
                errors[CONF_SERVER] = problem
            elif problem := await _name_problem(self.hass, SETUP_HOST, address):
                errors["base"] = "setup_" + problem
            else:
                try:
                    await self._laundry.open_setup(server)
                except OSError:
                    errors["base"] = "setup_port_taken"
                else:
                    return await self.async_step_wait()
        known = self.config_entry.data.get(CONF_SERVER, "laundry.lan")
        return self.async_show_form(
            step_id="wifi",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema({vol.Required(CONF_SERVER): str}), user_input or {CONF_SERVER: known}
            ),
            errors=errors,
            description_placeholders={
                "host": SETUP_HOST, "address": address, "port": str(SETUP_PORT), "minutes": str(SETUP_MINUTES),
            },
        )

    async def async_step_wait(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Wait for the machine."""
        if self._waiting is None:
            self._waiting = self.hass.async_create_task(
                self._laundry.wait_for_machine(set(self._laundry.machines)), eager_start=False
            )
        if not self._waiting.done():
            return self.async_show_progress(
                step_id="wait", progress_action="wait", progress_task=self._waiting,
                description_placeholders={"minutes": str(SETUP_MINUTES)},
            )
        self._did = self._waiting.result()
        self._waiting = None
        await self._laundry.close_setup()
        return self.async_show_progress_done(next_step_id="arrived" if self._did else "nothing")

    async def async_step_nothing(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """No machine came, or one that isn't known."""
        if (model := self._laundry.unknown_model) is not None:
            return self.async_abort(reason="unknown_model", description_placeholders={"model": model})
        return self.async_abort(reason="no_machine")

    async def async_step_arrived(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Go on with the move if the cloud integration has the same machine."""
        assert self._did is not None
        if migrate.make_plan(self.hass, self._laundry, self._laundry.machines[self._did]) is not None:
            return await self.async_step_confirm()
        return self.async_abort(reason="machine_added")

    # ---- the move from the cloud integration

    async def async_step_move(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Choose the machine to move."""
        plans = [
            did for did, machine in self._laundry.machines.items()
            if migrate.make_plan(self.hass, self._laundry, machine) is not None
        ]
        if not plans:
            return self.async_abort(reason="nothing_to_move")
        if (chosen := self._choose("move", plans, user_input)) is not None:
            return chosen
        return await self.async_step_confirm()

    async def async_step_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Show what the move does, then do it."""
        assert self._did is not None
        machine = self._laundry.machines[self._did]
        if (plan := migrate.make_plan(self.hass, self._laundry, machine)) is None:
            return self.async_abort(reason="nothing_to_move")
        errors = {}
        if user_input is not None:
            if machine.status is None:
                errors["base"] = "no_status"
            elif (failure := await self._run(migrate.move(self.hass, self._laundry, plan))) is None:
                return self.async_abort(reason="moved")
            else:
                return failure
        return self.async_show_form(
            step_id="confirm", data_schema=vol.Schema({}), errors=errors,
            description_placeholders={
                "machine": machine.model.kind,
                "take_over": _list(plan.pairs),
                "left": _list(plan.left),
                "follow": _list(plan.follow),
                "look_at": _list(plan.look_at),
            },
        )

    async def async_step_back(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Undo a move."""
        moved = [did for did in self._laundry.moves if did in self._laundry.machines]
        if not moved:
            return self.async_abort(reason="nothing_to_undo")
        if (chosen := self._choose("back", moved, user_input)) is not None:
            return chosen
        assert self._did is not None
        failure = await self._run(migrate.go_back(self.hass, self._laundry, self._did))
        return failure or self.async_abort(reason="moved_back")

    # ---- helpers

    def _choose(self, step: str, dids: list[str], user_input: Mapping[str, Any] | None) -> ConfigFlowResult | None:
        """Ask which machine. None once that is known."""
        if user_input is not None and user_input.get(CONF_MACHINE) in dids:
            self._did = user_input[CONF_MACHINE]
            return None
        machines = self._laundry.machines
        options = [
            SelectOptionDict(value=did, label=f"{machines[did].model.kind.capitalize()} ({machines[did].model.name})")
            for did in dids
        ]
        schema = vol.Schema(
            {vol.Required(CONF_MACHINE, default=dids[0]): SelectSelector(SelectSelectorConfig(options=options))}
        )
        return self.async_show_form(step_id=step, data_schema=schema)

    async def _run(self, work: Any) -> ConfigFlowResult | None:
        """Do it even if the window is closed meanwhile."""
        self._working = self.hass.async_create_task(work)
        try:
            await asyncio.shield(self._working)
        except HomeAssistantError as err:
            return self.async_abort(reason="failed", description_placeholders={"error": str(err)})
        except Exception as err:
            _LOGGER.exception("Unexpected problem")
            return self.async_abort(reason="failed", description_placeholders={"error": type(err).__name__})
        return None


def _list(entries: Any) -> str:
    return "\n".join(f"- `{entry}`" for entry in entries) or "- none"
