"""Test setting up, unloading and passively feeding Samsung Appliances BLE."""

import json
import logging
from pathlib import Path
from typing import Any
from unittest.mock import patch

from bluetooth_data_tools import monotonic_time_coarse
from habluetooth import BaseHaRemoteScanner
import pytest

import custom_components.samsung_ble as integration_package
from custom_components.samsung_ble.const import DOMAIN
from homeassistant.components import bluetooth
from homeassistant.components.bluetooth import (
    BluetoothCallbackMatcher,
    BluetoothChange,
    BluetoothScanningMode,
    BluetoothServiceInfoBleak,
)
from homeassistant.components.bluetooth.passive_update_processor import STORAGE_KEY
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfTemperature,
)
from homeassistant.core import (
    Event,
    EventStateChangedData,
    HomeAssistant,
    State,
    callback,
)
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM

from . import (
    FRIDGE_420C,
    FRIDGE_ADDRESS,
    FRIDGE_DOOR_OPEN,
    FRIDGE_IDLE,
    FRIDGE_SETPOINT_36F,
    GALAXY_BUDS_4209,
    SAMSUNG_TV_4204,
    SCAN_RSP,
    WASHER_FINISHED,
    WASHER_RUNNING,
)
from .common import (
    async_restart_home_assistant,
    inject_payload,
    inject_service_info,
    make_service_info,
    setup_entry,
)

WASHER_ADDRESS = "AA:BB:CC:DD:EE:01"
PROXY_SOURCE = "esp32-proxy"
PROXY_SCANNER_ADDRESS = "AA:BB:CC:DD:EE:FF"

INTEGRATION_DIR = Path(integration_package.__file__).parent

FRIDGE_STATUS_KEYS = {
    "sensor": {
        "signal_strength",
        "device_type",
        "fridge_temperature",
        "freezer_temperature",
    },
    "binary_sensor": {"door", "power_cool", "power_freeze", "quick_control_alert"},
}
WASHER_STATUS_KEYS = {
    "sensor": {
        "signal_strength",
        "device_type",
        "operation_status",
        "remaining_time",
        "progress",
        "cycle_phase",
    },
    "binary_sensor": {"smart_control", "power"},
}


def manufacturer_structure(payload: bytes) -> bytes:
    """Return the raw ``0xFF`` AD structure carrying a Samsung payload."""
    return bytes([len(payload) + 3, 0xFF, 0x75, 0x00]) + payload


def raw_adv(payload: bytes, *, flags: int) -> bytes:
    """Return the raw ADV_IND data of the appliance: flags + manufacturer data."""
    return bytes([0x02, 0x01, flags]) + manufacturer_structure(payload)


# What the appliance really sends on air (HackRF capture of channel 37).
RAW_ADV_IDENTITY = raw_adv(FRIDGE_420C, flags=0x04)
RAW_ADV_STATUS = raw_adv(FRIDGE_IDLE, flags=0x02)
RAW_ADV_STATUS_DOOR_OPEN = raw_adv(FRIDGE_DOOR_OPEN, flags=0x02)
# Scan response of the identity set: serial tail, complete local name, padding.
RAW_SCAN_RSP = manufacturer_structure(SCAN_RSP) + b"\x07\x09Fridge" + bytes(11)
# Scan response of the status set: 31 zero bytes.
RAW_EMPTY_SCAN_RSP = bytes(31)


def entity_id_for(
    hass: HomeAssistant, platform: str, key: str, address: str = FRIDGE_ADDRESS
) -> str:
    """Return the entity id of the entity with the given key."""
    entity_id = er.async_get(hass).async_get_entity_id(
        platform, DOMAIN, f"{address}-{key}"
    )
    assert entity_id is not None, f"{platform} {key} is not registered"
    return entity_id


def get_state(
    hass: HomeAssistant, platform: str, key: str, address: str = FRIDGE_ADDRESS
) -> State:
    """Return the state of the entity with the given key."""
    state = hass.states.get(entity_id_for(hass, platform, key, address))
    assert state is not None, f"{platform} {key} has no state"
    return state


def registered_keys(hass: HomeAssistant, entry_id: str) -> dict[str, set[str]]:
    """Return the entity keys registered for a config entry, by platform."""
    keys: dict[str, set[str]] = {}
    for entity in er.async_entries_for_config_entry(er.async_get(hass), entry_id):
        keys.setdefault(entity.domain, set()).add(entity.unique_id.split("-", 1)[1])
    return keys


def state_snapshot(hass: HomeAssistant) -> dict[str, tuple[str, dict[str, object]]]:
    """Return every state and its attributes, to detect any change."""
    return {
        state.entity_id: (state.state, dict(state.attributes))
        for state in hass.states.async_all()
    }


def device_states(hass: HomeAssistant, device_id: str) -> dict[str, str]:
    """Return the state of every enabled entity of a device."""
    return {
        entity.entity_id: state.state
        for entity in er.async_entries_for_device(er.async_get(hass), device_id)
        if (state := hass.states.get(entity.entity_id)) is not None
    }


def error_records(caplog: pytest.LogCaptureFixture) -> list[str]:
    """Return everything that was logged as an error or worse."""
    return [
        f"{record.name}: {record.getMessage()}"
        for record in caplog.records
        if record.levelno >= logging.ERROR
    ]


def record_states(hass: HomeAssistant, entity_id: str) -> list[str]:
    """Record every state an entity is given from now on."""
    seen: list[str] = []

    @callback
    def _async_changed(event: Event[EventStateChangedData]) -> None:
        new_state = event.data["new_state"]
        seen.append("removed" if new_state is None else new_state.state)

    async_track_state_change_event(hass, [entity_id], _async_changed)
    return seen


def spy_on_advertisements(hass: HomeAssistant, address: str) -> list[bytes | None]:
    """Record the Samsung payload of every advertisement dispatched for an address.

    This is the same matcher the coordinator registers, so an advertisement
    recorded here was handed to the integration as well.
    """
    seen: list[bytes | None] = []

    @callback
    def _async_seen(
        service_info: BluetoothServiceInfoBleak, change: BluetoothChange
    ) -> None:
        seen.append(service_info.manufacturer_data.get(0x0075))

    bluetooth.async_register_callback(
        hass,
        _async_seen,
        BluetoothCallbackMatcher(address=address, connectable=False),
        BluetoothScanningMode.PASSIVE,
    )
    return seen


async def test_setup_without_advertisement(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Test an entry loads before the appliance was heard, without entities."""
    entry = await setup_entry(hass)

    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.async_all() == []
    assert er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id) == []
    assert dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id) == []
    coordinator = entry.runtime_data
    assert coordinator.address == FRIDGE_ADDRESS
    assert coordinator.available is False
    assert coordinator.appliance.status is None
    assert coordinator.appliance.identity is None
    assert error_records(caplog) == []


async def test_first_status_frame_creates_entities(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Test the first status frame after setup creates the appliance entities."""
    hass.config.units = US_CUSTOMARY_SYSTEM
    entry = await setup_entry(hass)

    await inject_payload(hass, FRIDGE_IDLE)

    assert registered_keys(hass, entry.entry_id) == FRIDGE_STATUS_KEYS
    assert get_state(hass, "binary_sensor", "door").state == STATE_OFF
    assert get_state(hass, "binary_sensor", "power_cool").state == STATE_OFF
    assert get_state(hass, "binary_sensor", "power_freeze").state == STATE_OFF
    fridge = get_state(hass, "sensor", "fridge_temperature")
    assert fridge.state == "37"
    assert fridge.attributes["unit_of_measurement"] == UnitOfTemperature.FAHRENHEIT
    assert get_state(hass, "sensor", "freezer_temperature").state == "0"
    assert entry.runtime_data.available is True
    assert error_records(caplog) == []


async def test_setup_replays_last_advertisement(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Test an appliance heard before the entry was set up has states at once."""
    hass.config.units = US_CUSTOMARY_SYSTEM
    await inject_payload(hass, FRIDGE_420C)
    await inject_payload(hass, FRIDGE_DOOR_OPEN)

    entry = await setup_entry(hass)

    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.available is True
    assert get_state(hass, "binary_sensor", "door").state == STATE_ON
    assert get_state(hass, "sensor", "fridge_temperature").state == "37"
    assert get_state(hass, "sensor", "freezer_temperature").state == "0"
    assert error_records(caplog) == []


async def test_unload_entry(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Test unloading makes the entities unavailable and stops listening."""
    entry = await setup_entry(hass)
    await inject_payload(hass, FRIDGE_IDLE)
    door = entity_id_for(hass, "binary_sensor", "door")
    assert hass.states.get(door).state == STATE_OFF
    entity_ids = [state.entity_id for state in hass.states.async_all()]
    assert len(entity_ids) == 5

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.NOT_LOADED
    for entity_id in entity_ids:
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.state == STATE_UNAVAILABLE
        assert state.attributes["restored"] is True
    # The entities stay registered, so they come back when the entry does.
    assert registered_keys(hass, entry.entry_id) == FRIDGE_STATUS_KEYS

    # Nothing listens to the appliance any more.
    await inject_payload(hass, FRIDGE_DOOR_OPEN)
    assert hass.states.get(door).state == STATE_UNAVAILABLE
    assert error_records(caplog) == []


@pytest.mark.parametrize(
    "last_frame",
    [FRIDGE_IDLE, FRIDGE_420C, SCAN_RSP],
    ids=["status_frame_last", "identity_frame_last", "scan_response_last"],
)
async def test_reload_entry(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture, last_frame: bytes
) -> None:
    """Test a reloaded entry shows the last state and keeps following frames."""
    hass.config.units = US_CUSTOMARY_SYSTEM
    entry = await setup_entry(hass)
    await inject_payload(hass, FRIDGE_DOOR_OPEN)
    await inject_payload(hass, FRIDGE_IDLE)
    # Whatever the appliance sent last is replayed to the new coordinator.
    await inject_payload(hass, last_frame)
    old_coordinator = entry.runtime_data

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data is not old_coordinator
    assert get_state(hass, "binary_sensor", "door").state == STATE_OFF
    assert get_state(hass, "sensor", "fridge_temperature").state == "37"
    assert get_state(hass, "sensor", "freezer_temperature").state == "0"

    await inject_payload(hass, FRIDGE_DOOR_OPEN)
    assert get_state(hass, "binary_sensor", "door").state == STATE_ON

    await inject_payload(hass, FRIDGE_SETPOINT_36F)
    assert get_state(hass, "binary_sensor", "door").state == STATE_OFF
    assert get_state(hass, "sensor", "fridge_temperature").state == "36"
    assert (
        len(dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)) == 1
    )
    assert error_records(caplog) == []


async def test_setup_after_unload(hass: HomeAssistant) -> None:
    """Test an unloaded entry can be set up again and listens again."""
    entry = await setup_entry(hass)
    await inject_payload(hass, FRIDGE_IDLE)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert get_state(hass, "binary_sensor", "door").state == STATE_OFF
    await inject_payload(hass, FRIDGE_DOOR_OPEN)
    assert get_state(hass, "binary_sensor", "door").state == STATE_ON


async def test_restart_forgets_stored_status_values(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    """Test a stored door state is not published before a status frame arrives."""
    hass.config.units = US_CUSTOMARY_SYSTEM
    entry = await setup_entry(hass)
    await inject_payload(hass, FRIDGE_DOOR_OPEN)
    door = entity_id_for(hass, "binary_sensor", "door")
    assert hass.states.get(door).state == STATE_ON

    async with async_restart_home_assistant(hass, entry, US_CUSTOMARY_SYSTEM) as (
        restarted,
        restarted_entry,
    ):
        stored = hass_storage[STORAGE_KEY]["data"][entry.entry_id]
        assert stored["binary_sensor"]["entity_data"]["door___"] is True
        assert restarted.states.get(door).state == STATE_UNAVAILABLE
        seen = record_states(restarted, door)

        # The door was closed while Home Assistant was down, and the first
        # advertisement it hears is an identity frame, which has no status.
        await inject_payload(restarted, FRIDGE_420C)

        assert restarted_entry.runtime_data.available is True
        assert restarted_entry.runtime_data.appliance.status is None
        assert seen == [STATE_UNKNOWN]
        assert {
            get_state(restarted, "binary_sensor", key).state
            for key in ("door", "power_cool", "power_freeze")
        } == {STATE_UNKNOWN}
        # The temperatures are the exception: they are kept.
        assert get_state(restarted, "sensor", "fridge_temperature").state == "37"
        assert get_state(restarted, "sensor", "freezer_temperature").state == "0"

        await inject_payload(restarted, FRIDGE_IDLE)

        assert seen == [STATE_UNKNOWN, STATE_OFF]
        assert get_state(restarted, "binary_sensor", "power_cool").state == STATE_OFF
        assert get_state(restarted, "sensor", "fridge_temperature").state == "37"


async def test_restart_with_appliance_already_heard(hass: HomeAssistant) -> None:
    """Test stored status values are not published when entities are created."""
    hass.config.units = US_CUSTOMARY_SYSTEM
    entry = await setup_entry(hass)
    await inject_payload(hass, FRIDGE_DOOR_OPEN)
    door = entity_id_for(hass, "binary_sensor", "door")
    recorders: list[list[str]] = []

    @callback
    def hear_appliance(restarted: HomeAssistant) -> None:
        # The door was closed while Home Assistant was down.
        recorders.append(record_states(restarted, door))
        inject_service_info(restarted, make_service_info(FRIDGE_IDLE))

    async with async_restart_home_assistant(
        hass, entry, US_CUSTOMARY_SYSTEM, hear_appliance
    ) as (restarted, restarted_entry):
        assert restarted_entry.runtime_data.available is True
        (seen,) = recorders
        assert seen == [STATE_UNKNOWN, STATE_OFF]
        assert get_state(restarted, "binary_sensor", "door").state == STATE_OFF
        assert get_state(restarted, "sensor", "fridge_temperature").state == "37"
        assert get_state(restarted, "sensor", "freezer_temperature").state == "0"


async def test_restart_forgets_stored_washer_values(hass: HomeAssistant) -> None:
    """Test a washer does not come back as running before it says so."""
    entry = await setup_entry(
        hass,
        address=WASHER_ADDRESS,
        title="Samsung Washer",
        device_type=0x20,
        serial_tail=None,
    )
    await inject_payload(hass, WASHER_RUNNING, address=WASHER_ADDRESS)
    (device,) = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    running = device_states(hass, device.id)
    assert set(running.values()) == {"running", "85", "42", "none", STATE_ON}

    async with async_restart_home_assistant(hass, entry, US_CUSTOMARY_SYSTEM) as (
        restarted,
        restarted_entry,
    ):
        assert set(device_states(restarted, device.id)) == set(running)
        operation_status = entity_id_for(
            restarted, "sensor", "operation_status", WASHER_ADDRESS
        )
        seen = record_states(restarted, operation_status)

        await inject_payload(restarted, FRIDGE_420C, address=WASHER_ADDRESS)

        assert restarted_entry.runtime_data.appliance.status is None
        assert device_states(restarted, device.id) == dict.fromkeys(
            running, STATE_UNKNOWN
        )

        await inject_payload(restarted, WASHER_FINISHED, address=WASHER_ADDRESS)

        assert seen == [STATE_UNKNOWN, "ready"]
        assert (
            get_state(restarted, "sensor", "remaining_time", WASHER_ADDRESS).state
            == "0"
        )


async def test_reload_after_restart_keeps_values(hass: HomeAssistant) -> None:
    """Test stored values are only forgotten once per Home Assistant run."""
    hass.config.units = US_CUSTOMARY_SYSTEM
    entry = await setup_entry(hass)
    await inject_payload(hass, FRIDGE_IDLE)

    async with async_restart_home_assistant(hass, entry, US_CUSTOMARY_SYSTEM) as (
        restarted,
        restarted_entry,
    ):
        await inject_payload(restarted, FRIDGE_DOOR_OPEN)
        # The frame that is replayed to the reloaded entry has no status.
        await inject_payload(restarted, FRIDGE_420C)

        assert await restarted.config_entries.async_reload(restarted_entry.entry_id)
        await restarted.async_block_till_done()

        assert restarted_entry.runtime_data.appliance.status is None
        assert get_state(restarted, "binary_sensor", "door").state == STATE_ON
        assert get_state(restarted, "sensor", "fridge_temperature").state == "37"
        assert get_state(restarted, "sensor", "freezer_temperature").state == "0"


async def test_two_appliances_coexist(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Test a refrigerator and a washer on different addresses stay apart."""
    fridge_entry = await setup_entry(hass)
    washer_entry = await setup_entry(
        hass,
        address=WASHER_ADDRESS,
        title="Samsung Washer",
        device_type=0x20,
        serial_tail=None,
    )

    await inject_payload(hass, FRIDGE_IDLE)
    await inject_payload(hass, WASHER_RUNNING, address=WASHER_ADDRESS)

    assert registered_keys(hass, fridge_entry.entry_id) == FRIDGE_STATUS_KEYS
    assert registered_keys(hass, washer_entry.entry_id) == WASHER_STATUS_KEYS
    assert fridge_entry.runtime_data.appliance.device_type_name == "REFRIGERATOR"
    assert washer_entry.runtime_data.appliance.device_type_name == "WASHER"
    assert washer_entry.runtime_data.appliance.temperatures == {}
    assert fridge_entry.runtime_data.appliance.operation_status is None

    device_registry = dr.async_get(hass)
    (fridge_device,) = dr.async_entries_for_config_entry(
        device_registry, fridge_entry.entry_id
    )
    (washer_device,) = dr.async_entries_for_config_entry(
        device_registry, washer_entry.entry_id
    )
    assert fridge_device.id != washer_device.id
    assert fridge_device.name == "Samsung Refrigerator (231A)"
    assert fridge_device.model == "Refrigerator"
    assert washer_device.name == "Samsung Washer"
    assert washer_device.model == "Washer"

    assert device_states(hass, washer_device.id) == {
        entity_id_for(hass, "sensor", "operation_status", WASHER_ADDRESS): "running",
        entity_id_for(hass, "sensor", "remaining_time", WASHER_ADDRESS): "85",
        entity_id_for(hass, "sensor", "progress", WASHER_ADDRESS): "42",
        entity_id_for(hass, "sensor", "cycle_phase", WASHER_ADDRESS): "none",
        entity_id_for(hass, "binary_sensor", "smart_control", WASHER_ADDRESS): STATE_ON,
        entity_id_for(hass, "binary_sensor", "power", WASHER_ADDRESS): STATE_ON,
    }

    # A refrigerator frame only moves the refrigerator.
    washer_states = device_states(hass, washer_device.id)
    await inject_payload(hass, FRIDGE_DOOR_OPEN)
    assert get_state(hass, "binary_sensor", "door").state == STATE_ON
    assert device_states(hass, washer_device.id) == washer_states

    # A washer frame only moves the washer.
    fridge_states = device_states(hass, fridge_device.id)
    await inject_payload(hass, WASHER_FINISHED, address=WASHER_ADDRESS)
    assert (
        get_state(hass, "sensor", "operation_status", WASHER_ADDRESS).state == "ready"
    )
    assert get_state(hass, "sensor", "progress", WASHER_ADDRESS).state == "100"
    assert get_state(hass, "sensor", "cycle_phase", WASHER_ADDRESS).state == "finished"
    assert device_states(hass, fridge_device.id) == fridge_states

    # Unloading one appliance leaves the other one running.
    assert await hass.config_entries.async_unload(fridge_entry.entry_id)
    await hass.async_block_till_done()
    assert get_state(hass, "binary_sensor", "door").state == STATE_UNAVAILABLE
    await inject_payload(hass, WASHER_RUNNING, address=WASHER_ADDRESS)
    assert (
        get_state(hass, "sensor", "operation_status", WASHER_ADDRESS).state == "running"
    )
    assert washer_entry.state is ConfigEntryState.LOADED
    assert error_records(caplog) == []


IGNORED_ADVERTISEMENTS = [
    pytest.param(
        {"payload": bytes.fromhex("1005011c7a5e0d"), "company_id": 0x004C},
        id="other_company_id",
    ),
    pytest.param({"payload": SAMSUNG_TV_4204}, id="samsung_tv_4204"),
    pytest.param({"payload": GALAXY_BUDS_4209}, id="galaxy_buds_4209"),
    pytest.param({"payload": None}, id="no_manufacturer_data"),
    pytest.param({"payload": b""}, id="empty_samsung_payload"),
    pytest.param({"payload": bytes.fromhex("deadbeef00ff")}, id="garbage"),
    pytest.param({"payload": b"\xff" * 24}, id="padding_only"),
    pytest.param({"payload": bytes(range(64))}, id="long_garbage"),
    pytest.param({"payload": bytes(8)}, id="eight_bytes_not_a_serial"),
    pytest.param({"payload": b"\x42"}, id="half_a_prefix"),
    pytest.param({"payload": b"\x42\x1f"}, id="status_prefix_only"),
    pytest.param({"payload": b"\x42\x1f\x00"}, id="status_without_version"),
    pytest.param({"payload": b"\x42\x0c"}, id="identity_prefix_only"),
    pytest.param({"payload": FRIDGE_420C[:20]}, id="truncated_identity"),
    pytest.param(
        {"payload": None, "raw": bytes.fromhex("1bff7500421f0000")},
        id="raw_structure_longer_than_data",
    ),
    pytest.param(
        {"payload": None, "raw": bytes.fromhex("0201040000ff03ff75")},
        id="raw_garbage",
    ),
]


@pytest.mark.parametrize("advertisement", IGNORED_ADVERTISEMENTS)
async def test_ignored_advertisement_keeps_states(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    advertisement: dict[str, object],
) -> None:
    """Test an undecodable advertisement of the appliance changes nothing."""
    entry = await setup_entry(hass)
    await inject_payload(hass, FRIDGE_420C)
    await inject_payload(hass, FRIDGE_DOOR_OPEN)
    coordinator = entry.runtime_data
    appliance_before = coordinator.appliance.as_dict()
    states_before = state_snapshot(hass)
    assert len(states_before) == 5
    seen = spy_on_advertisements(hass, FRIDGE_ADDRESS)
    seen.clear()  # registering replays the last advertisement

    inject_service_info(hass, make_service_info(**advertisement))
    await hass.async_block_till_done()

    # The advertisement did reach the integration ...
    assert len(seen) == 1
    # ... which neither failed nor changed anything.
    assert error_records(caplog) == []
    assert coordinator.last_update_success is True
    assert coordinator.available is True
    assert coordinator.appliance.as_dict() == appliance_before
    assert state_snapshot(hass) == states_before
    assert entry.title == "Samsung Refrigerator (231A)"
    assert entry.state is ConfigEntryState.LOADED

    # The next real frame is still decoded.
    await inject_payload(hass, FRIDGE_IDLE)
    assert get_state(hass, "binary_sensor", "door").state == STATE_OFF


@pytest.mark.parametrize("advertisement", IGNORED_ADVERTISEMENTS)
async def test_ignored_advertisement_before_first_frame(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    advertisement: dict[str, object],
) -> None:
    """Test an undecodable first advertisement creates no state and no error."""
    entry = await setup_entry(hass)
    seen = spy_on_advertisements(hass, FRIDGE_ADDRESS)

    inject_service_info(hass, make_service_info(**advertisement))
    await hass.async_block_till_done()

    assert len(seen) == 1
    assert error_records(caplog) == []
    assert hass.states.async_all() == []
    coordinator = entry.runtime_data
    assert coordinator.last_update_success is True
    assert coordinator.appliance.status is None
    assert coordinator.appliance.identity is None
    assert coordinator.appliance.serial_tail is None
    assert entry.title == "Samsung Refrigerator (231A)"
    assert dict(entry.data) == {"device_type": 0x00, "serial_tail": "231A"}

    await inject_payload(hass, FRIDGE_IDLE)
    assert get_state(hass, "binary_sensor", "door").state == STATE_OFF


async def test_coordinator_is_passive(hass: HomeAssistant) -> None:
    """Test the coordinator listens passively for non-connectable advertisements."""
    entry = await setup_entry(hass)
    coordinator = entry.runtime_data

    assert coordinator.connectable is False
    assert coordinator.mode is BluetoothScanningMode.PASSIVE
    assert coordinator.address == FRIDGE_ADDRESS


async def test_never_connects(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Test a whole session never resolves a BLE device or opens a connection."""
    with (
        patch(
            "homeassistant.components.bluetooth.async_ble_device_from_address"
        ) as mock_ble_device,
        patch(
            "homeassistant.components.bluetooth.api.async_ble_device_from_address"
        ) as mock_api_ble_device,
        patch(
            "homeassistant.components.bluetooth.async_address_present"
        ) as mock_address_present,
        patch("bleak.BleakClient") as mock_client,
        patch("habluetooth.wrappers.HaBleakClientWrapper.connect") as mock_connect,
        patch("bleak_retry_connector.establish_connection") as mock_establish,
        patch(
            "homeassistant.components.bluetooth.async_request_active_scan"
        ) as mock_active_scan,
    ):
        entry = await setup_entry(hass)
        await inject_payload(hass, FRIDGE_420C)
        await inject_payload(hass, FRIDGE_IDLE)
        await inject_payload(hass, SCAN_RSP)
        await inject_payload(hass, FRIDGE_DOOR_OPEN)
        # Even an appliance that advertises as connectable is only listened to.
        await inject_payload(hass, FRIDGE_IDLE, connectable=True)
        assert get_state(hass, "binary_sensor", "door").state == STATE_OFF
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        await inject_payload(hass, FRIDGE_DOOR_OPEN)
        assert get_state(hass, "binary_sensor", "door").state == STATE_ON
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)

    mock_ble_device.assert_not_called()
    mock_api_ble_device.assert_not_called()
    mock_address_present.assert_not_called()
    mock_client.assert_not_called()
    mock_connect.assert_not_called()
    mock_establish.assert_not_called()
    mock_active_scan.assert_not_called()
    assert error_records(caplog) == []


@pytest.mark.parametrize(
    "forbidden",
    [
        "BleakClient",
        "establish_connection",
        "async_ble_device_from_address",
        "bleak_retry_connector",
        "BluetoothScanningMode.ACTIVE",
    ],
)
def test_source_never_uses_connection_api(forbidden: str) -> None:
    """Test no module of the integration refers to a BLE connection API."""
    sources = sorted(INTEGRATION_DIR.rglob("*.py"))
    assert sources

    offenders = [
        str(source.relative_to(INTEGRATION_DIR))
        for source in sources
        if forbidden in source.read_text(encoding="utf-8")
    ]

    assert offenders == []


def test_manifest_matchers_are_not_connectable() -> None:
    """Test discovery does not depend on a connectable advertisement."""
    manifest = json.loads((INTEGRATION_DIR / "manifest.json").read_text("utf-8"))

    assert manifest["bluetooth"]
    assert [matcher["connectable"] for matcher in manifest["bluetooth"]] == [
        False
    ] * len(manifest["bluetooth"])
    assert manifest["requirements"] == []
    assert manifest["iot_class"] == "local_push"


async def test_remote_proxy_service_infos(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Test advertisements relayed by a non-connectable Bluetooth proxy.

    An actively scanning proxy merges the scan response into the identity
    advertisement, so the manufacturer data only holds the 8-byte serial tail
    and the identity frame has to be recovered from the raw advertising data.
    """
    hass.config.units = US_CUSTOMARY_SYSTEM
    entry = await setup_entry(
        hass, title="Samsung Appliance", device_type=None, serial_tail=None
    )

    await inject_payload(
        hass,
        SCAN_RSP,
        name="Fridge",
        source=PROXY_SOURCE,
        connectable=False,
        raw=RAW_ADV_IDENTITY + RAW_SCAN_RSP,
    )
    appliance = entry.runtime_data.appliance
    assert appliance.serial_tail == "231A"
    assert appliance.setup_id == "RE06"
    assert appliance.owned is True
    assert appliance.status is None

    await inject_payload(
        hass,
        FRIDGE_IDLE,
        name="Fridge",
        source=PROXY_SOURCE,
        connectable=False,
        raw=RAW_ADV_STATUS + RAW_EMPTY_SCAN_RSP,
    )
    assert entry.title == "Samsung Refrigerator (231A)"
    assert get_state(hass, "binary_sensor", "door").state == STATE_OFF
    assert get_state(hass, "sensor", "fridge_temperature").state == "37"
    assert get_state(hass, "sensor", "freezer_temperature").state == "0"

    await inject_payload(
        hass,
        FRIDGE_DOOR_OPEN,
        name="Fridge",
        source=PROXY_SOURCE,
        connectable=False,
        raw=RAW_ADV_STATUS_DOOR_OPEN + RAW_EMPTY_SCAN_RSP,
    )
    assert get_state(hass, "binary_sensor", "door").state == STATE_ON

    last = bluetooth.async_last_service_info(hass, FRIDGE_ADDRESS, connectable=False)
    assert last is not None
    assert last.source == PROXY_SOURCE
    assert last.connectable is False
    assert last.raw == RAW_ADV_STATUS_DOOR_OPEN + RAW_EMPTY_SCAN_RSP
    # No connectable path to the appliance exists, and none is needed.
    assert (
        bluetooth.async_last_service_info(hass, FRIDGE_ADDRESS, connectable=True)
        is None
    )
    assert error_records(caplog) == []


class FakeProxyScanner(BaseHaRemoteScanner):
    """A remote scanner fed with raw advertising data, like an ESPHome proxy."""

    def inject_raw(self, raw: bytes, rssi: int = -70) -> None:
        """Report raw advertising data received from the appliance."""
        self._async_on_raw_advertisement(
            FRIDGE_ADDRESS, rssi, raw, {}, monotonic_time_coarse()
        )


@pytest.mark.parametrize(
    ("identity_raws", "status_raws", "door_open_raws", "serial_tail"),
    [
        pytest.param(
            (RAW_ADV_IDENTITY,),
            (RAW_ADV_STATUS,),
            (RAW_ADV_STATUS_DOOR_OPEN,),
            None,
            id="passive_proxy",
        ),
        pytest.param(
            (RAW_ADV_IDENTITY + RAW_SCAN_RSP,),
            (RAW_ADV_STATUS + RAW_EMPTY_SCAN_RSP,),
            (RAW_ADV_STATUS_DOOR_OPEN + RAW_EMPTY_SCAN_RSP,),
            "231A",
            id="active_proxy_merged_scan_response",
        ),
        pytest.param(
            (RAW_ADV_IDENTITY, RAW_SCAN_RSP),
            (RAW_ADV_STATUS, RAW_EMPTY_SCAN_RSP),
            (RAW_ADV_STATUS_DOOR_OPEN, RAW_EMPTY_SCAN_RSP),
            "231A",
            id="active_proxy_separate_scan_response",
        ),
    ],
)
async def test_remote_scanner_raw_advertisements(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    identity_raws: tuple[bytes, ...],
    status_raws: tuple[bytes, ...],
    door_open_raws: tuple[bytes, ...],
    serial_tail: str | None,
) -> None:
    """Test the on-air bytes of the appliance through a real remote scanner."""
    hass.config.units = US_CUSTOMARY_SYSTEM
    entry = await setup_entry(
        hass, title="Samsung Appliance", device_type=None, serial_tail=None
    )
    scanner = FakeProxyScanner(PROXY_SCANNER_ADDRESS, PROXY_SOURCE, None, False)
    # Stop the scanner's watchdog and unregister it when the entry unloads.
    entry.async_on_unload(scanner.async_setup())
    entry.async_on_unload(bluetooth.async_register_scanner(hass, scanner))
    appliance = entry.runtime_data.appliance

    async def receive(raws: tuple[bytes, ...]) -> None:
        for raw in raws:
            scanner.inject_raw(raw)
        await hass.async_block_till_done()

    await receive(identity_raws)
    assert appliance.setup_id == "RE06"
    assert appliance.wifi_mac == FRIDGE_ADDRESS
    assert appliance.serial_tail == serial_tail

    await receive(status_raws)
    assert get_state(hass, "binary_sensor", "door").state == STATE_OFF
    assert get_state(hass, "sensor", "fridge_temperature").state == "37"
    assert get_state(hass, "sensor", "freezer_temperature").state == "0"

    await receive(identity_raws)
    await receive(door_open_raws)
    assert get_state(hass, "binary_sensor", "door").state == STATE_ON
    assert get_state(hass, "sensor", "fridge_temperature").state == "37"

    await receive(identity_raws)
    await receive(status_raws)
    assert get_state(hass, "binary_sensor", "door").state == STATE_OFF

    assert dict(entry.data) == {"device_type": 0x00, "serial_tail": serial_tail}
    last = bluetooth.async_last_service_info(hass, FRIDGE_ADDRESS, connectable=False)
    assert last is not None
    assert last.source == PROXY_SCANNER_ADDRESS
    assert last.connectable is False
    assert last.raw is not None
    assert (
        bluetooth.async_last_service_info(hass, FRIDGE_ADDRESS, connectable=True)
        is None
    )
    assert error_records(caplog) == []

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
