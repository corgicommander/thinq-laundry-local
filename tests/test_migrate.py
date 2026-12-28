"""The move from lg_thinq, with a stand-in for that integration and an automation as people have them."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from homeassistant.components.event import EventEntity
from homeassistant.components.recorder import get_instance, history
from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigFlow
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import label_registry as lr
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import (
    MockConfigEntry,
    MockModule,
    MockPlatform,
    async_capture_events,
    mock_config_flow,
    mock_integration,
    mock_platform,
)

from custom_components.thinq_laundry_local import migrate
from custom_components.thinq_laundry_local.const import DOMAIN

from .machine import DIDS
from .test_integration import is_state, until

CLOUD = "lg_thinq"
KEPT = ("sensor.dryer_current_status", "sensor.dryer_remaining_time", "sensor.dryer_total_time", "event.dryer_notification", "event.dryer_error")


class CloudFlow(ConfigFlow):
    pass


class Cloud:
    """What the lg_thinq integration makes of a machine."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, kind, model, key, name):
        self._attr_translation_key, self._attr_name = key, name
        self._attr_unique_id = f"cloud-{kind}_{key}"
        self._attr_device_info = dr.DeviceInfo(
            identifiers={(CLOUD, f"cloud-{kind}")}, manufacturer="LGE", model=f"{model} (DEVICE_{kind.upper()})", name=kind.capitalize()
        )


class CloudSensor(Cloud, SensorEntity):
    pass


class CloudSwitch(Cloud, SwitchEntity):
    _attr_is_on = False


class CloudEvent(Cloud, EventEntity):
    pass


@pytest.fixture
async def cloud(hass, enable_custom_integrations):
    """The cloud integration with a washer and a dryer."""
    models = {"washer": "F3L2CYU__", "dryer": "RV13B6BSD_D_US_WIFI"}
    made = {}

    async def setup_entry(hass, entry):
        await hass.config_entries.async_forward_entry_setups(entry, ["sensor", "event", "switch"])

    async def unload_entry(hass, entry):
        await hass.config_entries.async_unload_platforms_or_raise(entry, ["sensor", "event", "switch"])

    mock_integration(hass, MockModule(CLOUD, async_setup_entry=setup_entry, async_unload_entry=unload_entry))
    mock_platform(hass, f"{CLOUD}.config_flow")

    def platform(domain, make):
        async def setup(hass, entry, add):
            entities = [entity for kind, model in models.items() for entity in make(kind, model)]
            made.update({(kind, e._attr_translation_key): e for e in entities for kind in models if kind in e._attr_unique_id})
            add(entities)

        mock_platform(hass, f"{CLOUD}.{domain}", MockPlatform(async_setup_entry=setup))

    def sensors(kind, model):
        status = CloudSensor(kind, model, "current_state", "Current status")
        status._attr_device_class, status._attr_native_value = SensorDeviceClass.ENUM, "power_off"
        status._attr_options = ["power_off", "initial", "running", "cooling", "end"]
        return [status, CloudSensor(kind, model, "remain", "Remaining time"), CloudSensor(kind, model, "total", "Total time")]

    def events(kind, model):
        note, error = CloudEvent(kind, model, "notification", "Notification"), CloudEvent(kind, model, "error", "Error")
        note._attr_event_types = ["washing_is_complete" if kind == "washer" else "drying_is_complete", "drying_failed"]
        error._attr_event_types = ["temperature_sensor_error"]
        return [note, error]

    platform("sensor", sensors)
    platform("event", events)
    platform("switch", lambda kind, model: [CloudSwitch(kind, model, "operation_power", "Power")])
    entry = MockConfigEntry(domain=CLOUD, title="ThinQ")
    entry.add_to_hass(hass)
    with mock_config_flow(CLOUD, CloudFlow):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        yield SimpleNamespace(entry_id=entry.entry_id, made=made)


@pytest.fixture
async def alerts(hass):
    """The automation of this house, with an event in place of the phone."""

    def choice(kind, done):
        entity = f"event.{kind}_notification"
        return {
            "conditions": [
                {"condition": "trigger", "id": kind},
                {"condition": "template", "value_template": f"{{{{ state_attr('{entity}', 'event_type') == '{done}' }}}}"},
            ],
            "sequence": [{"event": "phone", "event_data": {"title": f"{kind} done"}}],
        }

    config = [
        {
            "id": "laundry", "alias": "Laundry Notifications", "mode": "single",
            "triggers": [
                {"trigger": "state", "entity_id": "event.washer_notification", "id": "washer"},
                {"trigger": "state", "entity_id": "event.dryer_notification", "id": "dryer"},
            ],
            "actions": [{"choose": [choice("washer", "washing_is_complete"), choice("dryer", "drying_is_complete")]}],
        },
        {
            "id": "power", "alias": "Uses the power switch",
            "triggers": [{"trigger": "state", "entity_id": "switch.dryer_power"}],
            "actions": [{"event": "power"}],
        },
    ]
    assert await async_setup_component(hass, "automation", {"automation": config})
    await hass.async_block_till_done()
    return async_capture_events(hass, "phone")


def customise(hass, cloud):
    """Things people change."""
    registry, devices = er.async_get(hass), dr.async_get(hass)
    lr.async_get(hass).async_create("Laundry")
    ar.async_get(hass).async_create("Laundry room")
    registry.async_update_entity("sensor.dryer_current_status", name="Dryer now", icon="mdi:tshirt-crew", labels={"laundry"})
    registry.async_update_entity_options("sensor.dryer_current_status", "conversation", {"should_expose": True})
    device = devices.async_get_device_by_identifier((CLOUD, "cloud-dryer"), cloud.entry_id)
    devices.async_update_device(device.id, area_id="laundry_room", name_by_user="Our dryer")
    return device.id


async def run_flow(hass, entry, step):
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    flow = await hass.config_entries.options.async_configure(flow["flow_id"], {"next_step_id": step})
    if flow["type"] is FlowResultType.FORM and flow["step_id"] == step:
        flow = await hass.config_entries.options.async_configure(flow["flow_id"], {"machine": DIDS["dryer"]})
    return flow


async def test_move_and_back(recorder_mock, hass, cloud, alerts, make_entry, machines) -> None:
    registry, devices = er.async_get(hass), dr.async_get(hass)
    device_id = customise(hass, cloud)
    status = cloud.made["dryer", "current_state"]
    status._attr_native_value = "cooling"
    status.async_write_ha_state()
    note = cloud.made["dryer", "notification"]
    note._trigger_event("drying_is_complete")
    note.async_write_ha_state()
    await hass.async_block_till_done()
    assert [e.data["title"] for e in alerts] == ["dryer done"]  # it works with the cloud
    alerts.clear()
    begin = dt_util.utcnow() - timedelta(minutes=5)

    entry = await make_entry("dryer")
    dryer = await machines(entry, "dryer")
    assert registry.async_get("sensor.our_dryer_current_status") is None
    # A load that finished here before the move, which must not be announced again
    for name in ("STARTS_DRYING", "OFF_BLIP_TO_END", "END_TO_FINAL_OFF"):
        dryer.show(name)
    ours = registry.async_get_entity_id("sensor", DOMAIN, f"{DIDS['dryer']}_current_state")
    assert ours not in KEPT
    await until(hass, is_state(hass, ours, "power_off"))
    our_note = registry.async_get_entity_id("event", DOMAIN, f"{DIDS['dryer']}_notification")
    assert hass.states.get(our_note).attributes["event_type"] == "drying_is_complete"

    flow = await run_flow(hass, entry, "move")
    assert flow["step_id"] == "confirm"
    text = flow["description_placeholders"]
    assert all(entity_id in text["take_over"] for entity_id in KEPT)
    assert text["left"] == "- `switch.dryer_power`"
    assert text["follow"] == "- `automation.laundry_notifications`"
    assert text["look_at"] == "- `automation.uses_the_power_switch`"
    flow = await hass.config_entries.options.async_configure(flow["flow_id"], {})
    assert flow["reason"] == "moved"
    await hass.async_block_till_done()

    for entity_id in KEPT:
        assert registry.async_get(entity_id).platform == DOMAIN
        assert hass.states.get(entity_id) is not None
    now = registry.async_get("sensor.dryer_current_status")
    assert (now.name, now.icon, now.labels) == ("Dryer now", "mdi:tshirt-crew", {"laundry"})
    assert now.options["conversation"] == {"should_expose": True}
    device = devices.async_get(now.device_id)
    assert (device.area_id, device.name_by_user) == ("laundry_room", "Our dryer")
    assert devices.async_get(device_id).disabled
    assert hass.states.get("switch.dryer_power") is None
    assert registry.async_get("sensor.washer_current_status").platform == CLOUD  # the washer wasn't touched
    assert hass.states.get("sensor.washer_current_status").state == "power_off"
    assert hass.states.get("automation.laundry_notifications").state == "on"
    assert not alerts

    # The next load, heard by the same automation
    for name in ("STARTS_DRYING", "DRYING_TO_COOLING", "COOLING_TO_OFF_BLIP", "OFF_BLIP_TO_END"):
        dryer.show(name)
    await until(hass, is_state(hass, "sensor.dryer_current_status", "end"))
    assert [e.data["title"] for e in alerts] == ["dryer done"]
    alerts.clear()

    # The history goes on where the cloud's ended
    await get_instance(hass).async_block_till_done()
    found = await get_instance(hass).async_add_executor_job(
        history.state_changes_during_period, hass, begin, None, "sensor.dryer_current_status"
    )
    states = [state.state for state in found["sensor.dryer_current_status"]]
    assert states[:2] == ["power_off", "cooling"] and states[-1] == "end" and "running" in states, states

    # A restart of the cloud integration doesn't take anything back
    assert await hass.config_entries.async_reload(cloud.entry_id)
    await hass.async_block_till_done()
    assert all(registry.async_get(entity_id).platform == DOMAIN for entity_id in KEPT)
    assert not [s for s in hass.states.async_entity_ids() if s.endswith("_2") and registry.async_get(s).platform == CLOUD]
    assert (await run_flow(hass, entry, "move"))["reason"] == "nothing_to_move"

    # And back
    flow = await run_flow(hass, entry, "back")
    assert flow["reason"] == "moved_back"
    await hass.async_block_till_done()
    for entity_id in (*KEPT, "switch.dryer_power"):
        assert registry.async_get(entity_id).platform == CLOUD, entity_id
        assert hass.states.get(entity_id) is not None, entity_id
    now = registry.async_get("sensor.dryer_current_status")
    assert (now.name, now.icon, now.labels) == ("Dryer now", "mdi:tshirt-crew", {"laundry"})
    assert not alerts
    assert hass.states.get("automation.laundry_notifications").state == "on"
    ours = registry.async_get_entity_id("sensor", DOMAIN, f"{DIDS['dryer']}_current_state")
    assert hass.states.get(ours).state == "end"
    assert (await run_flow(hass, entry, "back"))["reason"] == "nothing_to_undo"
    note = cloud.made["dryer", "notification"]
    note._trigger_event("drying_is_complete")
    note.async_write_ha_state()
    await hass.async_block_till_done()
    assert [e.data["title"] for e in alerts] == ["dryer done"]


async def test_nothing_changes_if_it_fails(hass, cloud, alerts, make_entry, machines) -> None:
    registry = er.async_get(hass)
    customise(hass, cloud)
    entry = await make_entry("dryer")
    dryer = await machines(entry, "dryer")
    laundry = entry.runtime_data
    machine = laundry.machines[DIDS["dryer"]]
    flow = await run_flow(hass, entry, "move")
    flow = await hass.config_entries.options.async_configure(flow["flow_id"], {})
    assert flow["errors"] == {"base": "no_status"}
    assert not laundry.moves
    dryer.show("EB_IDLE")
    async with asyncio.timeout(5):
        while machine.status is None:
            await asyncio.sleep(0.02)

    update, count = registry.async_update_entity, 0

    def fails_halfway(entity_id, **changes):
        nonlocal count
        count += "new_entity_id" in changes
        if count == 3:
            count += 1
            raise ValueError("a surprise")
        return update(entity_id, **changes)

    with patch.object(registry, "async_update_entity", fails_halfway):
        flow = await run_flow(hass, entry, "move")
        flow = await hass.config_entries.options.async_configure(flow["flow_id"], {})
    assert flow["reason"] == "failed"
    await hass.async_block_till_done()
    for entity_id in (*KEPT, "switch.dryer_power"):
        assert registry.async_get(entity_id).platform == CLOUD, entity_id
        assert hass.states.get(entity_id) is not None, entity_id
    assert registry.async_get("sensor.dryer_current_status").name == "Dryer now"
    assert hass.states.get("automation.laundry_notifications").state == "on"
    assert not laundry.moves and not alerts
    # The second try works
    flow = await run_flow(hass, entry, "move")
    flow = await hass.config_entries.options.async_configure(flow["flow_id"], {})
    assert flow["reason"] == "moved"


async def test_after_the_cloud_integration_is_deleted(hass, cloud, alerts, make_entry, machines) -> None:
    registry = er.async_get(hass)
    entry = await make_entry("dryer")
    dryer = await machines(entry, "dryer")
    dryer.show("EB_IDLE")
    async with asyncio.timeout(5):
        while entry.runtime_data.machines[DIDS["dryer"]].status is None:
            await asyncio.sleep(0.02)
    flow = await run_flow(hass, entry, "move")
    assert (await hass.config_entries.options.async_configure(flow["flow_id"], {}))["reason"] == "moved"
    assert await hass.config_entries.async_remove(cloud.entry_id)
    await hass.async_block_till_done()
    assert all(registry.async_get(entity_id).platform == DOMAIN for entity_id in KEPT)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert all(hass.states.get(entity_id) is not None for entity_id in KEPT)
    assert migrate.find_cloud_device(hass, entry.runtime_data.machines[DIDS["dryer"]]) is None
