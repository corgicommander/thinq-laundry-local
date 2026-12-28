import asyncio
import json
import ssl
from datetime import timedelta
from types import SimpleNamespace

import aiohttp
import paho.mqtt.client as paho
import pytest
from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import async_capture_events, async_fire_time_changed

from custom_components.thinq_laundry_local import enroll
from custom_components.thinq_laundry_local import laundry as laundry_module
from custom_components.thinq_laundry_local.certs import new_authority, sign_request
from custom_components.thinq_laundry_local.const import DOMAIN
from custom_components.thinq_laundry_local.diagnostics import async_get_config_entry_diagnostics

from .conftest import free_port
from .machine import DIDS, FRAMES, Machine

pytestmark = pytest.mark.usefixtures("socket_enabled")


async def until(hass, check, timeout=8):
    async with asyncio.timeout(timeout):
        while not check():
            await asyncio.sleep(0.02)
    await hass.async_block_till_done()


def is_state(hass, entity_id, state):
    return lambda: hass.states.is_state(entity_id, state)


async def test_first_setup(hass, enable_custom_integrations) -> None:
    port = free_port()
    flow = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    done = await hass.config_entries.flow.async_configure(flow["flow_id"], {"port": port})
    assert done["type"] is FlowResultType.CREATE_ENTRY
    assert done["data"] == {"port": port, "machines": {}}
    await hass.async_block_till_done()
    assert done["result"].state is ConfigEntryState.LOADED
    # Asked directly, there is nothing to tell yet
    async with aiohttp.ClientSession() as session, session.get(f"https://127.0.0.1:{port + 1}/route", ssl=False) as answer:
        assert answer.status == 404
    assert await hass.config_entries.async_unload(done["result"].entry_id)


async def open_flow(hass, entry, way):
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    flow = await hass.config_entries.options.async_configure(flow["flow_id"], {"next_step_id": "add"})
    return await hass.config_entries.options.async_configure(flow["flow_id"], {"next_step_id": way})


async def test_redirect_a_machine(hass, names, make_entry, machines) -> None:
    """The router sends what a machine says to LG to us: port 443 to the second port, 8883 to the first."""
    hass.loop.set_debug(False)  # as in real life; otherwise asyncio reports each failed connection as an error
    entry = await make_entry()
    laundry, port = entry.runtime_data, entry.data["port"]
    broker = "a3phael99lf879.iot.us-west-2.amazonaws.com"
    dryer = Machine("dryer")
    # Before that it isn't let in, and its first try fails as it still trusts LG only
    dryer.pem_key()
    lg = new_authority()
    dryer.ca, dryer.certificate = lg["certificate"], sign_request(lg, dryer.request.decode())
    with pytest.raises(ssl.SSLError):
        await dryer.connect(port, broker)
    servers = await dryer.trust_again(port + 1)
    # The answer of LG for the US, as read on 2026-12-27
    assert servers == {
        "apiServer": "https://aic-common.lgthinq.com:443", "mqttServer": f"ssl://{broker}:8883",
        "httpsServer": "https://aic-mclip.lgthinq.com:443",
    }
    await dryer.connect(port, broker)
    assert dryer.refused
    await dryer.leave()

    flow = await open_flow(hass, entry, "redirect")
    assert flow["description_placeholders"] == {
        "address": "192.0.2.5", "port": str(port), "enroll_port": str(port + 1), "minutes": "60"
    }
    flow = await hass.config_entries.options.async_configure(flow["flow_id"], {})
    assert flow["type"] is FlowResultType.SHOW_PROGRESS
    await dryer.connect(port, broker)
    await dryer.register("deploy", lg=True)
    dryer.show("EB_IDLE")
    await until(hass, is_state(hass, "sensor.dryer_current_status", "power_off"))
    await asyncio.sleep(0.7)
    await hass.async_block_till_done()
    flow = await hass.config_entries.options.async_configure(flow["flow_id"])
    assert flow["reason"] == "machine_added"
    assert not laundry.adding

    # A power cut later: it fetches everything again, and nothing has to be opened for it
    await dryer.leave()
    assert await hass.config_entries.async_reload(entry.entry_id)
    await dryer.trust_again(port + 1)
    await dryer.connect(port, broker)
    await dryer.register("deploy", lg=True)
    dryer.show("STARTS_DRYING")
    await until(hass, is_state(hass, "sensor.dryer_current_status", "running"))
    await dryer.leave()

    # A name nobody has thought of: once with the general certificate, then with one of its own, and it is remembered
    other = "common.iot.aic.lgthinq.com"
    with pytest.raises(ssl.SSLError):
        await dryer.connect(port, other)
    await until(hass, lambda: other in entry.runtime_data._certificates._by_name)
    await dryer.connect(port, other)
    await dryer.leave()
    assert (await dryer.trust_again(port + 1))["mqttServer"] == f"ssl://{other}:8883"
    text = json.dumps(await async_get_config_entry_diagnostics(hass, entry), default=str)
    assert f"asked for the server {other}" in text


async def test_add_a_machine(hass, names, make_entry, machines) -> None:
    entry = await make_entry()
    laundry = entry.runtime_data

    flow = await open_flow(hass, entry, "wifi")

    async def submit(server):
        return await hass.config_entries.options.async_configure(flow["flow_id"], {"server": server})

    for bad, why in (
        ("192.0.2.5", "name_unsuitable"), ("homeassistant", "name_unsuitable"), ("ha.local", "name_unsuitable"),
        ("missing.lan", "name_unknown"),
    ):
        assert (await submit(bad))["errors"] == {"server": why}
    names["other.lan"] = "192.0.2.9"
    assert (await submit("other.lan"))["errors"] == {"server": "name_elsewhere"}
    names["common.lgthinq.com"] = "198.51.100.7"  # LG
    assert (await submit("laundry.lan"))["errors"] == {"base": "setup_name_elsewhere"}
    assert not laundry.adding
    names["common.lgthinq.com"] = "192.0.2.5"
    flow = await submit(" Laundry.LAN. ")
    assert flow["type"] is FlowResultType.SHOW_PROGRESS
    port = entry.data["port"]

    machine = Machine("dryer")
    servers = await machine.enroll(enroll.SETUP_PORT)
    assert servers == {"apiServer": f"https://laundry.lan:{port + 1}", "mqttServer": f"ssl://laundry.lan:{port}"}
    await machine.connect(laundry.server.port)
    await machine.register("preDeploy")
    await machine.hears("newProvisioning")
    await machine.register("deploy")
    clock = await machine.clock()
    now = dt_util.utcnow()
    assert list(clock[:3]) == [now.year % 100, now.month - 1, now.day]
    assert (await machine.hears("packet"))["data"] == "AA0EF0ED1121010000001800B5BB"
    machine.show("EB_IDLE")
    await until(hass, is_state(hass, "sensor.dryer_current_status", "power_off"))
    await asyncio.sleep(0.7)
    await hass.async_block_till_done()
    flow = await hass.config_entries.options.async_configure(flow["flow_id"])
    assert (flow["type"], flow["reason"]) == (FlowResultType.ABORT, "machine_added")
    assert not laundry.adding
    with pytest.raises(OSError):  # the port is closed again
        await asyncio.open_connection("127.0.0.1", enroll.SETUP_PORT)
    assert entry.data["machines"] == {DIDS["dryer"]: "RV13B6BSD_D_US_WIFI"}
    await machine.leave()


async def test_unknown_model(hass, names, make_entry) -> None:
    entry = await make_entry()
    flow = await open_flow(hass, entry, "wifi")
    flow = await hass.config_entries.options.async_configure(flow["flow_id"], {"server": "laundry.lan"})
    machine = Machine("dryer")
    await machine.enroll(enroll.SETUP_PORT)
    await machine.connect(entry.runtime_data.server.port)
    await machine.register("deploy", model="SOMETHING_ELSE")
    await asyncio.sleep(0.7)
    await hass.async_block_till_done()
    flow = await hass.config_entries.options.async_configure(flow["flow_id"])
    assert flow["reason"] == "unknown_model"
    assert flow["description_placeholders"] == {"model": "SOMETHING_ELSE"}
    assert not entry.data["machines"]
    await machine.leave()
    await hass.config_entries.async_unload(entry.entry_id)


async def test_whole_loads(hass, make_entry, machines) -> None:
    entry = await make_entry("washer", "dryer")
    washer, dryer = await machines(entry, "washer"), await machines(entry, "dryer")
    seen = async_capture_events(hass, "state_changed")

    def events(entity_id):
        return [
            e.data["new_state"].attributes["event_type"] for e in seen
            if e.data["entity_id"] == entity_id and e.data["new_state"].state not in ("unknown", "unavailable")
        ]

    for name, state in (
        ("COURSE_SPEEDWASH", "initial"), ("SELECTING_TO_WASHING", "running"), ("RINSING", "rinsing"), ("SPINNING", "spinning"),
    ):
        washer.show(name)
        await until(hass, is_state(hass, "sensor.washer_current_status", state))
    assert hass.states.get("sensor.washer_cycle").state == "speed_wash"
    assert hass.states.get("sensor.washer_total_time").state == "15"
    left = dt_util.parse_datetime(hass.states.get("sensor.washer_remaining_time").state) - dt_util.utcnow()
    assert timedelta(minutes=8.8) < left <= timedelta(minutes=9)
    assert hass.states.get("binary_sensor.washer_door").state == "off"
    assert not events("event.washer_notification")
    washer.show("COMPLETE")
    await until(hass, is_state(hass, "sensor.washer_current_status", "end"))
    assert events("event.washer_notification") == ["washing_is_complete"]
    assert hass.states.get("sensor.washer_remaining_time").state == "unknown"

    for name in ("STARTS_DRYING", "REMAINING_TICKS_DOWN", "DRYING_TO_COOLING", "COOLING_TO_OFF_BLIP", "OFF_BLIP_TO_END"):
        dryer.show(name)
    await until(hass, is_state(hass, "sensor.dryer_current_status", "end"))
    dryer.show("END_TO_FINAL_OFF")
    await until(hass, is_state(hass, "sensor.dryer_current_status", "power_off"))
    assert events("event.dryer_notification") == ["drying_is_complete"]
    assert not events("event.dryer_error")

    writes = len([e for e in seen if "dryer" in e.data["entity_id"]])
    for _ in range(20):  # the same thing every second is no news
        dryer.show("END_TO_FINAL_OFF")
    await asyncio.sleep(0.3)
    assert len([e for e in seen if "dryer" in e.data["entity_id"]]) == writes


async def test_error(hass, make_entry, machines) -> None:
    entry = await make_entry("dryer")
    dryer = await machines(entry, "dryer")
    dryer.show("STARTS_DRYING")
    await until(hass, is_state(hass, "sensor.dryer_current_status", "running"))
    raw = bytearray.fromhex(FRAMES["dryer"]["STARTS_DRYING"])
    raw[-31 + 2], raw[-31 + 2 + 6] = 5, 1  # the state error, with the code of tE1
    raw[-2] = (sum(raw[:-2]) & 255) ^ 0x55
    dryer.say("device_packet", raw.hex())
    await until(hass, is_state(hass, "sensor.dryer_current_status", "error"))
    assert hass.states.get("event.dryer_notification").attributes["event_type"] == "drying_failed"
    error = hass.states.get("event.dryer_error").attributes
    assert (error["event_type"], error["code"]) == ("temperature_sensor_error", "tE1")


@pytest.mark.parametrize("missed", [False, True])
async def test_restart_in_mid_load(hass, make_entry, machines, monkeypatch, missed) -> None:
    entry = await make_entry("dryer")
    dryer = await machines(entry, "dryer")
    dryer.show("STARTS_DRYING")
    await until(hass, is_state(hass, "sensor.dryer_current_status", "running"))
    assert await hass.config_entries.async_unload(entry.entry_id)
    await dryer.leave()
    later = timedelta(minutes=70 if missed else 10)
    monkeypatch.setattr(laundry_module, "dt_util", SimpleNamespace(utcnow=lambda: dt_util.utcnow() + later, now=dt_util.now))
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.dryer_current_status").state == "unavailable"
    assert hass.states.get("event.dryer_notification").state == "unknown"
    await dryer.connect(entry.runtime_data.server.port)  # with what it stored: no setup port is open
    assert not entry.runtime_data.adding
    await dryer.register("deploy")
    dryer.show("EB_IDLE" if missed else "DRYING_TO_COOLING")
    await until(hass, is_state(hass, "sensor.dryer_current_status", "power_off" if missed else "cooling"))
    if not missed:
        assert hass.states.get("event.dryer_notification").state == "unknown"
        dryer.show("COOLING_TO_OFF_BLIP")
        dryer.show("OFF_BLIP_TO_END")
        await until(hass, is_state(hass, "sensor.dryer_current_status", "end"))
    assert hass.states.get("event.dryer_notification").attributes["event_type"] == "drying_is_complete"


async def test_lost_connection(hass, make_entry, machines) -> None:
    entry = await make_entry("dryer")
    dryer = await machines(entry, "dryer")
    dryer.show("STARTS_DRYING")
    await until(hass, is_state(hass, "sensor.dryer_current_status", "running"))
    await dryer.leave(politely=False)
    await until(hass, is_state(hass, "binary_sensor.dryer_connected", "off"))
    assert hass.states.get("sensor.dryer_current_status").state == "running"  # it may be back in a moment
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=125))
    await hass.async_block_till_done()
    assert hass.states.get("sensor.dryer_current_status").state == "unavailable"
    assert hass.states.get("event.dryer_notification").state == "unknown"
    issue = (DOMAIN, f"offline_{DIDS['dryer']}")
    assert issue not in ir.async_get(hass).issues
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=3605))
    await hass.async_block_till_done()
    assert issue in ir.async_get(hass).issues
    await dryer.connect(entry.runtime_data.server.port)
    await dryer.register()
    dryer.show("REMAINING_TICKS_DOWN")
    await until(hass, is_state(hass, "sensor.dryer_current_status", "running"))
    assert issue not in ir.async_get(hass).issues


@pytest.mark.parametrize(
    ("ciphers", "tls"),
    [
        ("AES128-SHA:@SECLEVEL=0", ssl.TLSVersion.TLSv1_2),
        ("AES256-SHA:@SECLEVEL=0", ssl.TLSVersion.TLSv1_2),
        ("ECDHE-RSA-AES128-SHA:@SECLEVEL=0", ssl.TLSVersion.TLSv1_2),
        ("ECDHE-RSA-AES256-SHA384:@SECLEVEL=0", ssl.TLSVersion.TLSv1_2),
        ("ECDHE-RSA-AES128-GCM-SHA256", ssl.TLSVersion.TLSv1_2),
        ("ECDHE-RSA-AES128-SHA:@SECLEVEL=0", ssl.TLSVersion.TLSv1),
        ("AES128-SHA:@SECLEVEL=0", ssl.TLSVersion.TLSv1_1),
        ("DEFAULT", ssl.TLSVersion.TLSv1_3),
    ],
)
async def test_old_encryption(hass, make_entry, machines, ciphers, tls) -> None:
    entry = await make_entry("washer")
    washer = await machines(entry, "washer", ciphers=ciphers, tls=tls)
    washer.show("WASHING")
    await until(hass, is_state(hass, "sensor.washer_current_status", "running"))


async def test_strangers(hass, make_entry, machines) -> None:
    """Somebody else in the network."""
    hass.loop.set_debug(False)  # as in real life; otherwise asyncio reports each failed connection as an error
    entry = await make_entry("dryer")
    port = entry.runtime_data.server.port
    dryer = await machines(entry, "dryer")
    dryer.show("EB_IDLE")
    await until(hass, is_state(hass, "sensor.dryer_current_status", "power_off"))

    # An id that isn't known, while no machine is being set up
    stranger = Machine("washer")
    stranger.ca, stranger.certificate, stranger.key = dryer.ca, dryer.certificate, dryer.key
    await stranger.connect(port)
    assert stranger.refused
    await stranger.leave()
    # Saying something in the name of another machine
    entry.runtime_data.machines[DIDS["washer"]] = entry.runtime_data.machines[DIDS["dryer"]]
    await stranger.connect(port, protocol=paho.MQTTv311)
    assert not stranger.refused
    stranger.say("device_packet", FRAMES["dryer"]["STARTS_DRYING"], did=DIDS["dryer"])
    await asyncio.sleep(0.3)
    assert hass.states.get("sensor.dryer_current_status").state == "power_off"
    del entry.runtime_data.machines[DIDS["washer"]]
    await stranger.leave()

    # Nonsense, with and without TLS
    plain = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    plain.check_hostname, plain.verify_mode = False, ssl.CERT_NONE
    connect = b"\x10\x30\x00\x04MQTT\x04\x02\x00\x3c\x00\x24" + DIDS["dryer"].encode()
    for how, data in (
        (None, b"GET / HTTP/1.1\r\n\r\n"), (plain, b"GET / HTTP/1.1\r\n\r\n"), (plain, b"\x10\xff\xff\xff\xff\xff"),
        (plain, b"\x10\xff\xff\xff\x7f"), (plain, b"\x10\x02\x00\x50"), (plain, b"\x30\x00"),
        (plain, connect + b"\x32\x03\x00\x00\x01"), (plain, connect + b"\xf0\x00"),
    ):
        reader, writer = await asyncio.open_connection("127.0.0.1", port, ssl=how)
        writer.write(data)
        async with asyncio.timeout(5):
            try:
                await reader.read()
            except OSError:
                pass
        writer.close()
    await hass.async_block_till_done()
    # The dryer reconnects and is heard again
    await dryer.leave()
    await dryer.connect(port)
    await dryer.register()
    dryer.show("STARTS_DRYING")
    await until(hass, is_state(hass, "sensor.dryer_current_status", "running"))
    dryer.client.publish(f"clip/message/devices/{dryer.did}", b"{not json", qos=1)
    dryer.client.publish(f"clip/message/devices/{dryer.did}", b"[1]\0\xff", qos=2)
    dryer.say("deploy", "odd")
    dryer.show("DRYING_TO_COOLING")
    await until(hass, is_state(hass, "sensor.dryer_current_status", "cooling"))


async def test_diagnostics_have_no_ids(hass, make_entry, machines, authority) -> None:
    entry = await make_entry("dryer")
    dryer = await machines(entry, "dryer")
    dryer.show("STARTS_DRYING")
    await until(hass, is_state(hass, "sensor.dryer_current_status", "running"))
    text = json.dumps(await async_get_config_entry_diagnostics(hass, entry), default=str)
    assert "RTK_RTL8711am" in text and "state 50 (running), 57 min left" in text and "got its certificate" in text
    assert DIDS["dryer"] not in text and "0123456789ab" not in text and "PRIVATE" not in text


async def test_remove_a_machine(hass, make_entry, machines) -> None:
    entry = await make_entry("dryer")
    await machines(entry, "dryer")
    device = dr.async_get(hass).async_get_device_by_identifier((DOMAIN, DIDS["dryer"]), entry.entry_id)
    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert dr.async_get(hass).async_get(device.id) is None
