import socket

import pytest
from homeassistant.config_entries import ConfigEntryState
from pytest_homeassistant.common import MockConfigEntry

from custom_components.thinq_laundry_local import config_flow, enroll, laundry
from custom_components.thinq_laundry_local.certs import new_authority
from custom_components.thinq_laundry_local.const import DOMAIN

from .machine import DIDS, MODELS, Machine


def free_port():
    """A port that is free, and the next one too."""
    while True:
        with socket.socket(socket.AF_INET6) as first, socket.socket(socket.AF_INET6) as second:
            first.bind(("::", 0))
            port = first.getsockname()[1]
            try:
                second.bind(("::", port + 1))
            except OSError, OverflowError:
                continue
            return port


@pytest.fixture(scope="session")
def authority():
    return new_authority()


@pytest.fixture(autouse=True)
def quick(monkeypatch, authority, socket_enabled):
    """The same certificate authority for all tests, any free port, and shorter waits."""
    monkeypatch.setattr(laundry, "new_authority", lambda: dict(authority))
    monkeypatch.setattr(enroll, "SETUP_PORT", free_port())
    monkeypatch.setattr(laundry, "NEW_PROVISIONING_DELAY", 0.1)
    monkeypatch.setattr(laundry, "FIRST_STATUS_DELAY", 0.05)

    async def ours(hass):
        return "192.0.2.5"

    monkeypatch.setattr(config_flow, "async_get_source_ip", ours)


@pytest.fixture
def names(hass, monkeypatch):
    """What the DNS server says."""
    known = {"laundry.lan": "192.0.2.5", "common.lgthinq.com": "192.0.2.5"}

    real = hass.loop.getaddrinfo

    async def lookup(host, port, **more):
        if host is None or not host.endswith((".lan", ".com")):
            return await real(host, port, **more)
        if host not in known:
            raise socket.gaierror
        return [(socket.AF_INET, 1, 6, "", (known[host], 0))]

    monkeypatch.setattr(hass.loop, "getaddrinfo", lookup)
    return known


@pytest.fixture
def make_entry(hass, enable_custom_integrations):
    made = []

    async def make(*kinds):
        entry = MockConfigEntry(
            domain=DOMAIN, title="Laundry",
            data={"server": "laundry.lan", "port": free_port(), "machines": {DIDS[kind]: MODELS[kind] for kind in kinds}},
        )
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        made.append(entry)
        return entry

    return make


@pytest.fixture
async def machines(hass, socket_enabled):
    """Makes machines, and hangs up at the end."""
    made = []

    async def make(entry, kind, step="deploy", **more):
        """A machine that has been set up and is connected."""
        machine = Machine(kind, **more)
        made.append(machine)
        await entry.runtime_data.open_setup("laundry.lan")
        await machine.enroll(enroll.SETUP_PORT)
        if DIDS[kind] in entry.runtime_data.machines:
            await entry.runtime_data.close_setup()
        await machine.connect(entry.runtime_data.server.port)
        await machine.register(step)
        return machine

    yield make
    for machine in made:
        await machine.leave()
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.state is ConfigEntryState.LOADED:
            await hass.config_entries.async_unload(entry.entry_id)
