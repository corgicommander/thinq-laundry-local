"""The machines, and everything that is known about them."""

from __future__ import annotations

import asyncio
import logging
import re
from collections import deque
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from . import protocol
from .certs import Certificates, new_authority
from .const import CONF_MACHINES, CONF_PORT, CONF_SERVER, DOMAIN, OFFLINE_AFTER, OFFLINE_NOTICE, SETUP_MINUTES
from .cycle import FAILED, Cycle
from .enroll import EnrollServer
from .mqtt import MqttServer

_LOGGER = logging.getLogger(__name__)

LG_NAME = re.compile(r"([a-z0-9-]+\.)+(lgthinq|amazonaws)\.com")
NEW_MACHINE = f"{DOMAIN}_new_machine"  # dispatcher signal
CHECK = timedelta(minutes=1)
QUIET = 600  # seconds after which an idle machine is asked how it is
NEW_PROVISIONING_DELAY = 4
FIRST_STATUS_DELAY = 2


def storage(hass: HomeAssistant) -> Store[dict[str, Any]]:
    """Where the certificate authority, the loads and the moves are kept. Not readable by other users."""
    return Store(hass, 1, DOMAIN, private=True, atomic_writes=True)


class Machine:
    """A washer or dryer."""

    def __init__(self, hass: HomeAssistant, did: str, model: protocol.Model, cycle: Cycle) -> None:
        self.hass, self.did, self.model, self.cycle = hass, did, model, cycle
        self.connected = False
        self.online = False  # like connected, but a short interruption doesn't count
        self.status: protocol.Status | None = None
        self.finish: datetime | None = None  # when the load should be done
        self.asked = self.heard = 0.0
        self._listeners: list[Callable[[str | None], None]] = []

    @callback
    def listen(self, listener: Callable[[str | None], None]) -> CALLBACK_TYPE:
        """Call a function on every change, with what has just happened to the load, if anything."""
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    @callback
    def tell(self, news: str | None = None) -> None:
        """Tell the entities."""
        for listener in list(self._listeners):
            listener(news)

    @callback
    def update(self, status: protocol.Status) -> str | None:
        """Take in a status."""
        now = dt_util.utcnow()
        news = self.cycle.feed(status, now.timestamp())
        if not self.cycle.loaded or self.cycle.due is None:
            self.finish = None
        else:
            finish = now + timedelta(minutes=status.remaining)
            # The minutes that are left jump, so the time would move back and forth all the time.
            if self.finish is None or abs(finish - self.finish) > timedelta(seconds=90):
                self.finish = finish.replace(microsecond=0)
        self.status = status
        return news


class Laundry:
    """Runs the two servers and knows the machines."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass, self.entry = hass, entry
        self.machines: dict[str, Machine] = {}
        self.moves: dict[str, Any] = {}  # what the move from the cloud integration changed, by machine
        self.server = MqttServer(self._welcome, self._connection, self._message)
        self.enroll: EnrollServer | None = None
        self.adding = False  # whether a new machine may connect
        self.log: deque[str] = deque(maxlen=200)  # for diagnostics, without ids
        self.unknown_model: str | None = None
        self.set_up: set[str] = set()  # machines that got a certificate since the setup port was opened
        self._store = storage(hass)
        self._stored: dict[str, Any] = {}
        self._certificates: Certificates | None = None
        self._names: set[str] = set()
        self._timers: dict[tuple[str, str], CALLBACK_TYPE] = {}
        self._stopped = False

    # ---- start and stop

    async def load(self) -> None:
        """Read what was stored, or make it."""
        self._stored = await self._store.async_load() or {}
        if "authority" not in self._stored:
            self._stored["authority"] = await self.hass.async_add_executor_job(new_authority)
            await self._store.async_save(self._stored)
        self.moves = self._stored.setdefault("moves", {})
        cycles = self._stored.setdefault("cycles", {})
        for did, model in self.entry.data[CONF_MACHINES].items():
            self.machines[did] = Machine(self.hass, did, protocol.MODELS[model], Cycle.restore(cycles.get(did, {})))

    async def start(self) -> None:
        """Open the two ports the machines need all the time. Raises OSError if one is taken."""
        loop = self.hass.loop

        def prepare() -> Certificates:
            certificates = Certificates(
                self._stored["authority"],
                lambda name: loop.call_soon_threadsafe(self._name_asked, name),
                lambda reason: loop.call_soon_threadsafe(self._note, None, f"TLS failed: {reason}"),
            )
            if server := self.entry.data.get(CONF_SERVER):
                certificates.prepare(server)
            return certificates

        self._certificates = await self.hass.async_add_executor_job(prepare)
        port = self.entry.data[CONF_PORT]
        self.enroll = EnrollServer(self._stored["authority"], port + 1, port, self._setup_step)
        self.enroll.server, self.enroll.broker = self.entry.data.get(CONF_SERVER), self._stored.get("broker")
        await self.enroll.start(self._certificates.context)
        await self.server.start(self._certificates.context, port)
        self._timers["", "check"] = async_track_time_interval(self.hass, self._check, CHECK)
        for machine in self.machines.values():
            self._later(machine.did, "notice", OFFLINE_NOTICE, self._notice)

    async def stop(self) -> None:
        """Close the ports."""
        self._stopped = True
        for cancel in self._timers.values():
            cancel()
        self._timers.clear()
        await self.close_setup()
        if self.enroll is not None:
            await self.enroll.stop()
        await self.server.stop()
        await self.save()
        for did in self.machines:
            ir.async_delete_issue(self.hass, DOMAIN, f"offline_{did}")

    async def save(self) -> None:
        """Store the loads and moves now."""
        await self._store.async_save(self._content())

    @callback
    def _content(self) -> dict[str, Any]:
        self._stored["cycles"] = {did: machine.cycle.as_dict() for did, machine in self.machines.items()}
        return self._stored

    # ---- setting up a machine

    async def open_setup(self, server: str | None = None) -> None:
        """Let a new machine in for a while.

        With `server`, our own name, for one in Wi-Fi setup: it asks port 443 first. Raises OSError if that is taken.
        """
        assert self.enroll is not None and self._certificates is not None
        if server is not None:
            await self.hass.async_add_executor_job(self._certificates.prepare, server)
            await self.enroll.open_setup_port()
            self.enroll.server = server
            if server != self.entry.data.get(CONF_SERVER):
                self.hass.config_entries.async_update_entry(self.entry, data={**self.entry.data, CONF_SERVER: server})
        self.unknown_model, self.adding = None, True
        self.set_up.clear()
        self._later("", "setup", SETUP_MINUTES * 60, lambda _: self.hass.async_create_task(self.close_setup()))
        self._note(None, "new machines may connect")

    async def close_setup(self) -> None:
        """Let no more new machines in."""
        self._cancel("", "setup")
        if self.adding:
            self.adding = False
            self._note(None, "no more new machines")
        if self.enroll is not None:
            await self.enroll.close_setup_port()

    @callback
    def _setup_step(self, what: str, did: str | None) -> None:
        self._note(None, what)
        if did is not None:
            self.set_up.add(did.lower())

    @callback
    def _name_asked(self, name: str) -> None:
        """A machine wants to talk to a server of this name."""
        if name in self._names or len(self._names) > 100:
            return
        self._names.add(name)
        self._note(None, f"asked for the server {name[:80] or '(no name)'}")
        if not LG_NAME.fullmatch(name):
            return
        assert self._certificates is not None and self.enroll is not None
        # A name that is new to us gets the general certificate this time, and one of its own the next time.
        self.hass.async_add_executor_job(self._certificates.prepare, name)
        if ".iot." in name and name != self.enroll.broker:
            self.enroll.broker = self._stored["broker"] = name
            self._store.async_delay_save(self._content, 1)

    async def forget(self, did: str) -> None:
        """Remove a machine."""
        self.machines.pop(did, None)
        self.moves.pop(did, None)
        self._cancel(did, "notice")
        ir.async_delete_issue(self.hass, DOMAIN, f"offline_{did}")
        self._store_machines()
        await self.save()

    @callback
    def _store_machines(self) -> None:
        self.hass.config_entries.async_update_entry(
            self.entry,
            data={**self.entry.data, CONF_MACHINES: {did: machine.model.id for did, machine in self.machines.items()}},
        )

    # ---- what the servers report

    @callback
    def _welcome(self, did: str) -> bool:
        return did in self.machines or self.adding

    @callback
    def _connection(self, did: str, connected: bool) -> None:
        machine = self.machines.get(did)
        self._note(machine, "connected" if connected else "disconnected")
        if machine is None or self._stopped:
            return
        machine.connected = connected
        if not connected:
            machine.cycle.lost()
            self._later(did, "offline", OFFLINE_AFTER, self._offline)
            self._later(did, "notice", OFFLINE_NOTICE, self._notice)
        else:
            self._cancel(did, "offline")
            self._cancel(did, "notice")
            ir.async_delete_issue(self.hass, DOMAIN, f"offline_{did}")
        machine.tell()

    @callback
    def _message(self, did: str, topic: str, payload: bytes) -> None:
        if (message := protocol.parse(payload)) is None:
            return
        command = message.get("cmd")
        if command in ("preDeploy", "deploy"):
            self._registered(did, command, topic, message)
            return
        if (machine := self.machines.get(did)) is None:
            return
        if command == "device_packet":
            self._packet(machine, str(message.get("data")))
        elif command == "req_timesync":
            self.server.send(did, protocol.time_sync(did, dt_util.utcnow()))
        elif command != "completeProvisioning_ack":
            self._note(machine, f"sent {str(command)[:40]}")

    @callback
    def _registered(self, did: str, step: str, topic: str, message: dict[str, Any]) -> None:
        model = protocol.MODELS.get(str(message.get("kind")))
        data = message.get("data")
        info = data.get("appInfo") if isinstance(data, dict) else None
        info = info if isinstance(info, dict) else {}
        self.server.send(did, protocol.complete_provisioning(did, step, topic))
        if (machine := self.machines.get(did)) is None:
            if model is None:
                self.unknown_model = str(message.get("kind"))[:60]
                self._note(None, f"unknown model {self.unknown_model}")
                return
            machine = self.machines[did] = Machine(self.hass, did, model, Cycle())
            machine.connected = True
            self._store_machines()
            async_dispatcher_send(self.hass, NEW_MACHINE, machine)
        self._note(machine, f"registered ({step}), module {info.get('modemType')} {info.get('appVersion')}")
        if step == "preDeploy":
            self._later(did, "provision", NEW_PROVISIONING_DELAY, self._ask_deploy)
        else:
            self._cancel(did, "provision")
        self._later(did, "first", FIRST_STATUS_DELAY, self._ask)

    @callback
    def _ask_deploy(self, did: str) -> None:
        self.server.send(did, protocol.new_provisioning(did))

    @callback
    def _ask(self, did: str) -> None:
        if (machine := self.machines.get(did)) is not None:
            machine.asked = self.hass.loop.time()
            self.server.send(did, protocol.ask_status(did))

    @callback
    def _packet(self, machine: Machine, data: str) -> None:
        status = protocol.read(machine.model, data)
        if status is None:
            return
        machine.heard = self.hass.loop.time()
        shown = (machine.online, machine.status, machine.finish)
        before, loaded, due = machine.status, machine.cycle.loaded, machine.cycle.due
        machine.online = True
        news = machine.update(status)
        if before is None or before.code != status.code:
            self._note(machine, f"state {status.code} ({status.state}), {status.remaining} min left")
        if news is not None:
            self._note(machine, news if news != FAILED or status.error is None else f"{news}: {status.error[0]}")
        cycle = machine.cycle
        if loaded != cycle.loaded or (due is None) != (cycle.due is None) or abs((due or 0) - (cycle.due or 0)) > 120:
            self._store.async_delay_save(self._content, 1)
        if news is not None or shown != (True, machine.status, machine.finish):  # the dryer reports every second
            machine.tell(news)

    # ---- time passing

    @callback
    def _check(self, _now: datetime) -> None:
        """Ask a machine that has gone quiet. They report changes by themselves, but this makes sure."""
        now = self.hass.loop.time()
        for machine in self.machines.values():
            quiet = CHECK.total_seconds() - 5 if machine.cycle.loaded else QUIET
            if machine.connected and now - max(machine.heard, machine.asked) >= quiet:
                self._ask(machine.did)

    @callback
    def _offline(self, did: str) -> None:
        if (machine := self.machines.get(did)) is not None:
            machine.online = False
            machine.tell()

    @callback
    def _notice(self, did: str) -> None:
        if (machine := self.machines.get(did)) is None:
            return
        ir.async_create_issue(
            self.hass, DOMAIN, f"offline_{did}", is_fixable=False, severity=ir.IssueSeverity.WARNING,
            translation_key="offline",
            translation_placeholders={
                "machine": machine.model.kind, "port": str(self.server.port), "enroll_port": str(self.server.port + 1),
            },
        )

    @callback
    def _later(self, did: str, what: str, delay: float, action: Callable[[str], Any]) -> None:
        self._cancel(did, what)

        @callback
        def run(_now: datetime) -> None:
            self._timers.pop((did, what), None)
            action(did)

        self._timers[did, what] = async_call_later(self.hass, delay, run)

    @callback
    def _cancel(self, did: str, what: str) -> None:
        if (cancel := self._timers.pop((did, what), None)) is not None:
            cancel()

    @callback
    def _note(self, machine: Machine | None, what: str) -> None:
        who = machine.model.kind if machine else "somebody"
        self.log.append(f"{dt_util.now():%m-%d %H:%M:%S} {who}: {what}")
        _LOGGER.debug("%s: %s", who, what)

    async def wait_for_machine(self, known: set[str]) -> str | None:
        """Wait until a machine that isn't among `known`, or is being set up again, has reported its status.

        None when the time is up, or for a model that isn't known.
        """
        begin = self.hass.loop.time()
        while self.adding:
            for did, machine in self.machines.items():
                if machine.heard > begin and (did not in known or did in self.set_up):
                    return did
            if self.unknown_model is not None:
                return None
            await asyncio.sleep(0.5)
        return None
