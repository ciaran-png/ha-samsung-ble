"""Test the Samsung Appliances BLE coordinator."""

from copy import deepcopy
import logging
import random
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from custom_components.samsung_ble.const import (
    CONF_DEVICE_TYPE,
    CONF_SERIAL_TAIL,
    DOMAIN,
)
from custom_components.samsung_ble.coordinator import SamsungBleData
from custom_components.samsung_ble.protocol import CompartmentTemp, DaDeviceType
from homeassistant.components import bluetooth
from homeassistant.components.bluetooth import (
    BluetoothCallbackMatcher,
    BluetoothChange,
    BluetoothScanningMode,
    BluetoothServiceInfoBleak,
)
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import STATE_OFF, STATE_ON
from homeassistant.core import HomeAssistant, State, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo

from . import (
    FRIDGE_420C,
    FRIDGE_420C_WITH_SCAN_RSP,
    FRIDGE_ADDRESS,
    FRIDGE_DOOR_OPEN,
    FRIDGE_DOOR_OPEN_WITH_SCAN_RSP,
    FRIDGE_IDLE,
    FRIDGE_IDLE_WITH_SCAN_RSP,
    FRIDGE_POWER_COOL,
    FRIDGE_SETPOINT_36F,
    SCAN_RSP,
    WASHER_FINISHED,
    WASHER_RUNNING,
)
from .common import inject_payload, inject_service_info, make_service_info, setup_entry
from .helpers import async_capture_events

WASHER_ADDRESS = "AA:BB:CC:DD:EE:01"

STATUS_PREFIX = b"\x42\x1f"
IDENTITY_PREFIX = b"\x42\x0c"

# A status frame of an appliance type this integration has no name for.
UNKNOWN_TYPE_STATUS = bytes.fromhex("421fee00") + b"\xff" * 20


def manufacturer_structure(payload: bytes) -> bytes:
    """Return the raw ``0xFF`` AD structure carrying a Samsung payload."""
    return bytes([len(payload) + 3, 0xFF, 0x75, 0x00]) + payload


def raw_adv(payload: bytes, *, flags: int) -> bytes:
    """Return the raw ADV_IND data of the appliance: flags + manufacturer data."""
    return bytes([0x02, 0x01, flags]) + manufacturer_structure(payload)


# Scan response of the identity set: serial tail, complete local name, padding.
RAW_SCAN_RSP = manufacturer_structure(SCAN_RSP) + b"\x07\x09Fridge" + bytes(11)


async def setup_unknown_appliance(hass: HomeAssistant, **kwargs: Any) -> ConfigEntry:
    """Set up an entry that was created before anything was known."""
    return await setup_entry(
        hass,
        **{
            "title": "Samsung Appliance",
            "device_type": None,
            "serial_tail": None,
            **kwargs,
        },
    )


def single_device(hass: HomeAssistant, entry: ConfigEntry) -> dr.DeviceEntry:
    """Return the one device of a config entry."""
    devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert len(devices) == 1
    return devices[0]


def get_state(
    hass: HomeAssistant, platform: str, key: str, address: str = FRIDGE_ADDRESS
) -> State:
    """Return the state of the entity with the given key."""
    entity_id = er.async_get(hass).async_get_entity_id(
        platform, DOMAIN, f"{address}-{key}"
    )
    assert entity_id is not None, f"{platform} {key} is not registered"
    state = hass.states.get(entity_id)
    assert state is not None, f"{platform} {key} has no state"
    return state


def error_records(caplog: pytest.LogCaptureFixture) -> list[str]:
    """Return everything that was logged as an error or worse."""
    return [
        f"{record.name}: {record.getMessage()}"
        for record in caplog.records
        if record.levelno >= logging.ERROR
    ]


def metadata_updates(mock_update_entry: MagicMock) -> list[dict[str, Any]]:
    """Return the keyword arguments of the entry updates made by the integration.

    Home Assistant itself also updates the entry once, to remember the
    Bluetooth discovery that was aborted because the appliance is already
    configured. That call only passes ``discovery_keys`` and is not counted.
    """
    return [
        dict(call.kwargs)
        for call in mock_update_entry.call_args_list
        if "data" in call.kwargs or "title" in call.kwargs
    ]


async def test_coordinator_before_first_advertisement(hass: HomeAssistant) -> None:
    """Test the coordinator describes the appliance from the entry data."""
    entry = await setup_entry(
        hass,
        address=WASHER_ADDRESS,
        title="Samsung Washer (77XZ)",
        device_type=0x20,
        serial_tail="77XZ",
    )
    coordinator = entry.runtime_data

    assert coordinator.address == WASHER_ADDRESS
    assert coordinator.entry is entry
    assert coordinator.available is False
    assert coordinator.appliance.device_type_id is None
    assert coordinator.device_type_id == 0x20
    assert coordinator.device_info == DeviceInfo(
        name="Samsung Washer (77XZ)", manufacturer="Samsung", model="Washer"
    )


async def test_device_info_without_known_type(hass: HomeAssistant) -> None:
    """Test no model is claimed while the appliance type is unknown."""
    entry = await setup_unknown_appliance(hass)
    coordinator = entry.runtime_data

    assert coordinator.device_type_id is None
    assert coordinator.device_info == DeviceInfo(
        name="Samsung Appliance", manufacturer="Samsung"
    )


async def test_live_type_wins_over_entry_data(hass: HomeAssistant) -> None:
    """Test the type that is broadcast takes precedence over the stored one."""
    entry = await setup_entry(hass)
    coordinator = entry.runtime_data
    assert coordinator.device_type_id == DaDeviceType.REFRIGERATOR

    await inject_payload(hass, WASHER_RUNNING)

    assert coordinator.device_type_id == DaDeviceType.WASHER
    assert coordinator.device_info == DeviceInfo(
        name=entry.title, manufacturer="Samsung", model="Washer"
    )


@pytest.mark.parametrize(
    ("device_type", "payload", "device_info"),
    [
        pytest.param(
            None,
            FRIDGE_420C,
            DeviceInfo(name="Kitchen", manufacturer="Samsung"),
            id="type_unknown",
        ),
        pytest.param(
            0x00,
            FRIDGE_420C,
            DeviceInfo(name="Kitchen", manufacturer="Samsung", model="Refrigerator"),
            id="type_from_entry",
        ),
        pytest.param(
            None,
            WASHER_RUNNING,
            DeviceInfo(name="Kitchen", manufacturer="Samsung", model="Washer"),
            id="type_from_broadcast",
        ),
    ],
)
async def test_device_is_described_without_deprecated_access(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    device_type: int | None,
    payload: bytes,
    device_info: DeviceInfo,
) -> None:
    """Test Home Assistant having nothing to report about the device description.

    In current releases a device info is a dataclass, and Home Assistant
    reports an integration that still reads or writes it like a mapping.
    """
    entry = await setup_entry(
        hass, title="Kitchen", device_type=device_type, serial_tail=None
    )

    await inject_payload(hass, payload)

    assert entry.runtime_data.device_info == device_info
    assert [
        record.getMessage()
        for record in caplog.records
        if record.name == "homeassistant.helpers.frame"
    ] == []


@pytest.mark.parametrize(
    "payload",
    [FRIDGE_IDLE, FRIDGE_420C, SCAN_RSP, b"", b"\x00", bytes.fromhex("deadbeef")],
    ids=["status", "identity", "scan_response", "empty", "one_byte", "garbage"],
)
async def test_update_method_returns_data(hass: HomeAssistant, payload: bytes) -> None:
    """Test the update method hands the merged appliance to the platforms."""
    entry = await setup_entry(hass)
    coordinator = entry.runtime_data

    data = coordinator._async_handle_advertisement(make_service_info(payload, rssi=-71))

    assert isinstance(data, SamsungBleData)
    assert data.appliance is coordinator.appliance
    assert data.rssi == -71
    assert data.device_info == coordinator.device_info


@pytest.mark.parametrize(
    ("elapsed", "rssi", "published"),
    [
        pytest.param(0.2, -64, -60, id="4_db_weaker"),
        pytest.param(0.2, -56, -60, id="4_db_stronger"),
        pytest.param(0.2, -65, -65, id="5_db_weaker"),
        pytest.param(0.2, -55, -55, id="5_db_stronger"),
        pytest.param(59.5, -61, -60, id="before_60_s"),
        pytest.param(60.0, -61, -61, id="after_60_s"),
    ],
)
async def test_signal_strength_is_rate_limited(
    hass: HomeAssistant, elapsed: float, rssi: int, published: int
) -> None:
    """Test a new signal strength needs a 5 dB move or a 60 s old value."""
    entry = await setup_entry(hass)
    coordinator = entry.runtime_data
    first = coordinator._async_handle_advertisement(
        make_service_info(FRIDGE_IDLE, rssi=-60, monotonic_time=1000.0)
    )
    assert first.rssi == -60

    data = coordinator._async_handle_advertisement(
        make_service_info(FRIDGE_420C, rssi=rssi, monotonic_time=1000.0 + elapsed)
    )

    assert data.rssi == published


async def test_signal_strength_refresh_counts_from_published_value(
    hass: HomeAssistant,
) -> None:
    """Test advertisements that are not published do not postpone the refresh."""
    entry = await setup_entry(hass)
    coordinator = entry.runtime_data
    coordinator._async_handle_advertisement(
        make_service_info(FRIDGE_IDLE, rssi=-60, monotonic_time=1000.0)
    )
    ignored = coordinator._async_handle_advertisement(
        make_service_info(FRIDGE_420C, rssi=-62, monotonic_time=1059.5)
    )
    assert ignored.rssi == -60

    data = coordinator._async_handle_advertisement(
        make_service_info(FRIDGE_IDLE, rssi=-63, monotonic_time=1060.0)
    )

    assert data.rssi == -63


async def test_entity_values_before_first_advertisement(hass: HomeAssistant) -> None:
    """Test no entity holds a value before the appliance was heard."""
    entry = await setup_entry(hass)

    assert entry.runtime_data.async_entity_values() == {
        "binary_sensor": {},
        "sensor": {},
    }


async def test_entity_values(hass: HomeAssistant) -> None:
    """Test the values the entities hold are listed by platform and key."""
    entry = await setup_entry(hass)
    coordinator = entry.runtime_data
    await inject_payload(hass, FRIDGE_420C, rssi=-58)
    await inject_payload(hass, FRIDGE_POWER_COOL, rssi=-58)
    await inject_payload(hass, FRIDGE_DOOR_OPEN, rssi=-58)

    assert coordinator.async_entity_values() == {
        "binary_sensor": {
            "smartthings_onboarded": True,
            "door": True,
            "power_cool": False,
            "power_freeze": False,
            "quick_control_alert": False,
        },
        "sensor": {
            "signal_strength": -58,
            "setup_id": "RE06",
            "wifi_mac": FRIDGE_ADDRESS,
            "device_type": "refrigerator",
            "fridge_temperature": 37,
            "freezer_temperature": 0,
        },
    }
    # It is what the entities show, whether they are enabled or not.
    assert get_state(hass, "binary_sensor", "door").state == STATE_ON
    assert get_state(hass, "sensor", "freezer_temperature").state is not None


async def test_entity_values_after_reload(hass: HomeAssistant) -> None:
    """Test a reload keeps the entity values the appliance state no longer explains."""
    entry = await setup_entry(hass)
    await inject_payload(hass, FRIDGE_DOOR_OPEN)
    # The frame that is replayed to the reloaded entry carries no status.
    await inject_payload(hass, FRIDGE_420C)
    before = entry.runtime_data.async_entity_values()

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    coordinator = entry.runtime_data
    assert coordinator.appliance.status is None
    assert coordinator.appliance.door_open is None
    assert get_state(hass, "binary_sensor", "door").state == STATE_ON
    assert coordinator.async_entity_values() == before
    assert before["binary_sensor"]["door"] is True


async def test_forget_restored_values(hass: HomeAssistant) -> None:
    """Test forgetting stored values keeps the entities and the named keys."""
    entry = await setup_entry(hass)
    coordinator = entry.runtime_data
    await inject_payload(hass, FRIDGE_DOOR_OPEN)
    # Unloading is what hands the current values to the restore data.
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    before = deepcopy(coordinator.restore_data)
    assert before["binary_sensor"]["entity_data"]["door___"] is True
    assert before["sensor"]["entity_data"]["freezer_temperature___"] == 0

    coordinator.async_forget_restored_values({"fridge_temperature"})

    restore_data = coordinator.restore_data
    assert restore_data["binary_sensor"]["entity_data"] == {}
    assert restore_data["sensor"]["entity_data"] == {"fridge_temperature___": 37}
    assert {
        platform: {**restored, "entity_data": before[platform]["entity_data"]}
        for platform, restored in restore_data.items()
    } == before


async def test_metadata_learned_from_status_then_scan_response(
    hass: HomeAssistant,
) -> None:
    """Test the type and the serial tail complete the entry and the device."""
    entry = await setup_unknown_appliance(hass)
    assert dict(entry.data) == {CONF_DEVICE_TYPE: None, CONF_SERIAL_TAIL: None}

    await inject_payload(hass, FRIDGE_IDLE)

    assert dict(entry.data) == {CONF_DEVICE_TYPE: 0x00, CONF_SERIAL_TAIL: None}
    assert entry.title == "Samsung Refrigerator"
    device = single_device(hass, entry)
    assert device.name == "Samsung Refrigerator"
    assert device.model == "Refrigerator"
    assert device.manufacturer == "Samsung"

    await inject_payload(hass, SCAN_RSP)

    assert dict(entry.data) == {CONF_DEVICE_TYPE: 0x00, CONF_SERIAL_TAIL: "231A"}
    assert entry.title == "Samsung Refrigerator (231A)"
    device = single_device(hass, entry)
    assert device.name == "Samsung Refrigerator (231A)"
    assert device.model == "Refrigerator"
    assert device.manufacturer == "Samsung"
    assert device.name_by_user is None
    # The entities follow the new device name.
    door = get_state(hass, "binary_sensor", "door")
    assert door.attributes["friendly_name"] == "Samsung Refrigerator (231A) Door"
    assert entry.state is ConfigEntryState.LOADED


@pytest.mark.parametrize(
    ("incomplete", "serial_tail", "title"),
    [
        pytest.param(
            FRIDGE_IDLE[:10],
            None,
            "Samsung Refrigerator",
            id="cut-after-fridge-temperature",
        ),
        pytest.param(
            FRIDGE_DOOR_OPEN[:18], None, "Samsung Refrigerator", id="cut-after-door"
        ),
        pytest.param(
            bytes.fromhex("421f000002" + "01024d22" + "03010f" + "ff" * 12) + SCAN_RSP,
            "231A",
            "Samsung Refrigerator (231A)",
            id="impossible-length-with-scan-response",
        ),
    ],
)
async def test_metadata_learned_from_incomplete_status_frame(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    incomplete: bytes,
    serial_tail: str | None,
    title: str,
) -> None:
    """Test half a frame completes the entry without being taken for a state."""
    entry = await setup_unknown_appliance(hass)

    await inject_payload(hass, incomplete)

    coordinator = entry.runtime_data
    assert coordinator.device_type_id == DaDeviceType.REFRIGERATOR
    assert dict(entry.data) == {CONF_DEVICE_TYPE: 0x00, CONF_SERIAL_TAIL: serial_tail}
    assert entry.title == title
    device = single_device(hass, entry)
    assert device.name == title
    assert device.model == "Refrigerator"
    # Nothing the frame said about the refrigerator itself is shown.
    assert coordinator.appliance.temperatures == {}
    assert coordinator.async_entity_values() == {
        "binary_sensor": {},
        "sensor": {"signal_strength": -60, "device_type": "refrigerator"},
    }
    assert error_records(caplog) == []

    await inject_payload(hass, FRIDGE_DOOR_OPEN)
    assert get_state(hass, "binary_sensor", "door").state == STATE_ON


async def test_metadata_learned_from_replayed_advertisement(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Test the advertisement replayed while setting up completes the entry."""
    await inject_payload(hass, FRIDGE_IDLE_WITH_SCAN_RSP)

    entry = await setup_unknown_appliance(hass)

    assert entry.state is ConfigEntryState.LOADED
    assert dict(entry.data) == {CONF_DEVICE_TYPE: 0x00, CONF_SERIAL_TAIL: "231A"}
    assert entry.title == "Samsung Refrigerator (231A)"
    device = single_device(hass, entry)
    assert device.name == "Samsung Refrigerator (231A)"
    assert device.model == "Refrigerator"
    assert get_state(hass, "binary_sensor", "door").state == STATE_OFF
    assert error_records(caplog) == []


async def test_metadata_learned_identity_first(hass: HomeAssistant) -> None:
    """Test a device created from an identity frame is described later on."""
    entry = await setup_unknown_appliance(hass)

    await inject_payload(hass, FRIDGE_420C)

    # An identity frame does not tell what kind of appliance this is.
    assert dict(entry.data) == {CONF_DEVICE_TYPE: None, CONF_SERIAL_TAIL: None}
    assert entry.title == "Samsung Appliance"
    device = single_device(hass, entry)
    assert device.name == "Samsung Appliance"
    assert device.model is None
    assert device.manufacturer == "Samsung"

    await inject_payload(hass, FRIDGE_IDLE)

    assert dict(entry.data) == {CONF_DEVICE_TYPE: 0x00, CONF_SERIAL_TAIL: None}
    assert entry.title == "Samsung Refrigerator"
    device = single_device(hass, entry)
    assert device.name == "Samsung Refrigerator"
    assert device.model == "Refrigerator"

    await inject_payload(hass, FRIDGE_420C_WITH_SCAN_RSP)

    assert dict(entry.data) == {CONF_DEVICE_TYPE: 0x00, CONF_SERIAL_TAIL: "231A"}
    assert entry.title == "Samsung Refrigerator (231A)"
    device = single_device(hass, entry)
    assert device.name == "Samsung Refrigerator (231A)"
    assert device.model == "Refrigerator"


async def test_serial_tail_learned_before_type(hass: HomeAssistant) -> None:
    """Test a serial tail that arrives first is kept when the type follows."""
    entry = await setup_unknown_appliance(hass)

    await inject_payload(hass, FRIDGE_420C_WITH_SCAN_RSP)

    assert dict(entry.data) == {CONF_DEVICE_TYPE: None, CONF_SERIAL_TAIL: "231A"}
    assert entry.title == "Samsung Appliance (231A)"
    assert single_device(hass, entry).name == "Samsung Appliance (231A)"

    await inject_payload(hass, FRIDGE_IDLE)

    assert dict(entry.data) == {CONF_DEVICE_TYPE: 0x00, CONF_SERIAL_TAIL: "231A"}
    assert entry.title == "Samsung Refrigerator (231A)"
    device = single_device(hass, entry)
    assert device.name == "Samsung Refrigerator (231A)"
    assert device.model == "Refrigerator"


async def test_unknown_appliance_type_is_remembered(hass: HomeAssistant) -> None:
    """Test an appliance type without a name keeps the generic title."""
    entry = await setup_unknown_appliance(hass)

    await inject_payload(hass, UNKNOWN_TYPE_STATUS)

    assert dict(entry.data) == {CONF_DEVICE_TYPE: 0xEE, CONF_SERIAL_TAIL: None}
    assert entry.title == "Samsung Appliance"
    device = single_device(hass, entry)
    assert device.name == "Samsung Appliance"
    assert device.model == "Appliance"
    assert entry.runtime_data.appliance.device_type_name == "UNKNOWN_0xEE"


async def test_user_title_is_preserved(hass: HomeAssistant) -> None:
    """Test a title chosen by the user survives while the data is completed."""
    entry = await setup_unknown_appliance(hass, title="Kitchen Fridge")

    await inject_payload(hass, FRIDGE_IDLE)

    assert entry.title == "Kitchen Fridge"
    assert dict(entry.data) == {CONF_DEVICE_TYPE: 0x00, CONF_SERIAL_TAIL: None}
    device = single_device(hass, entry)
    assert device.name == "Kitchen Fridge"
    assert device.model == "Refrigerator"

    await inject_payload(hass, SCAN_RSP)

    assert entry.title == "Kitchen Fridge"
    assert dict(entry.data) == {CONF_DEVICE_TYPE: 0x00, CONF_SERIAL_TAIL: "231A"}
    device = single_device(hass, entry)
    assert device.name == "Kitchen Fridge"
    assert device.model == "Refrigerator"


async def test_title_renamed_while_running_is_preserved(hass: HomeAssistant) -> None:
    """Test a title the user changes after setup is not overwritten."""
    entry = await setup_unknown_appliance(hass)
    await inject_payload(hass, FRIDGE_IDLE)
    assert entry.title == "Samsung Refrigerator"

    hass.config_entries.async_update_entry(entry, title="Garage Fridge")
    await hass.async_block_till_done()
    await inject_payload(hass, SCAN_RSP)

    assert entry.title == "Garage Fridge"
    assert dict(entry.data) == {CONF_DEVICE_TYPE: 0x00, CONF_SERIAL_TAIL: "231A"}
    # The device still carried its generated name, so that one is completed.
    assert single_device(hass, entry).name == "Samsung Refrigerator (231A)"
    assert entry.state is ConfigEntryState.LOADED


async def test_device_renamed_by_user_is_untouched(hass: HomeAssistant) -> None:
    """Test the name a user gave to the device survives a metadata update."""
    entry = await setup_unknown_appliance(hass)
    await inject_payload(hass, FRIDGE_IDLE)
    device_registry = dr.async_get(hass)
    device = single_device(hass, entry)
    device_registry.async_update_device(device.id, name_by_user="Kitchen fridge")
    await hass.async_block_till_done()

    await inject_payload(hass, SCAN_RSP)

    assert entry.title == "Samsung Refrigerator (231A)"
    device = single_device(hass, entry)
    assert device.name_by_user == "Kitchen fridge"
    assert device.name == "Samsung Refrigerator (231A)"
    door = get_state(hass, "binary_sensor", "door")
    assert door.attributes["friendly_name"] == "Kitchen fridge Door"


@pytest.mark.parametrize(
    "advertisement",
    [
        pytest.param({"payload": FRIDGE_IDLE_WITH_SCAN_RSP}, id="32_byte_status"),
        pytest.param({"payload": FRIDGE_420C_WITH_SCAN_RSP}, id="32_byte_identity"),
        pytest.param({"payload": SCAN_RSP}, id="bare_scan_response"),
        pytest.param(
            {
                "payload": FRIDGE_420C,
                "raw": raw_adv(FRIDGE_420C, flags=0x04) + RAW_SCAN_RSP,
            },
            id="raw_advertising_data",
        ),
        pytest.param(
            {"payload": None, "raw": raw_adv(FRIDGE_420C, flags=0x04) + RAW_SCAN_RSP},
            id="raw_advertising_data_only",
        ),
    ],
)
async def test_serial_tail_sources(
    hass: HomeAssistant, advertisement: dict[str, Any]
) -> None:
    """Test every way a scanner can deliver the serial number tail."""
    entry = await setup_entry(hass, title="Samsung Refrigerator", serial_tail=None)
    await inject_payload(hass, FRIDGE_DOOR_OPEN)
    assert entry.runtime_data.appliance.serial_tail is None
    assert entry.title == "Samsung Refrigerator"

    inject_service_info(hass, make_service_info(**advertisement))
    await hass.async_block_till_done()

    assert entry.runtime_data.appliance.serial_tail == "231A"
    assert dict(entry.data) == {CONF_DEVICE_TYPE: 0x00, CONF_SERIAL_TAIL: "231A"}
    assert entry.title == "Samsung Refrigerator (231A)"
    assert single_device(hass, entry).name == "Samsung Refrigerator (231A)"


@pytest.mark.parametrize(
    "tail",
    [
        b"231a\x04\x02\x08\x08",
        b"23 A\x04\x02\x08\x08",
        b"\x00\x00\x00\x00\x04\x02\x08\x08",
        b"\xff\xff\xff\xff\xff\xff\xff\xff",
    ],
    ids=["lowercase", "space", "zeros", "padding"],
)
async def test_invalid_serial_tail_is_not_stored(
    hass: HomeAssistant, tail: bytes
) -> None:
    """Test a scan response that is not a serial number tail is not remembered."""
    entry = await setup_entry(hass, title="Samsung Refrigerator", serial_tail=None)

    await inject_payload(hass, tail)
    await inject_payload(hass, FRIDGE_IDLE + tail)

    assert entry.runtime_data.appliance.serial_tail is None
    assert dict(entry.data) == {CONF_DEVICE_TYPE: 0x00, CONF_SERIAL_TAIL: None}
    assert entry.title == "Samsung Refrigerator"
    assert get_state(hass, "binary_sensor", "door").state == STATE_OFF


async def test_no_entry_update_when_nothing_changed(hass: HomeAssistant) -> None:
    """Test frames that teach nothing new never write the config entry."""
    entry = await setup_entry(hass)
    # Create the device first, so its creation is not mistaken for an update.
    await inject_payload(hass, FRIDGE_IDLE)
    device = single_device(hass, entry)
    device_events = async_capture_events(hass, dr.EVENT_DEVICE_REGISTRY_UPDATED)
    title_and_data = (entry.title, dict(entry.data))

    with patch.object(
        hass.config_entries,
        "async_update_entry",
        wraps=hass.config_entries.async_update_entry,
    ) as mock_update_entry:
        for payload in (
            FRIDGE_420C,
            FRIDGE_DOOR_OPEN,
            SCAN_RSP,
            FRIDGE_IDLE,
            FRIDGE_420C_WITH_SCAN_RSP,
            FRIDGE_DOOR_OPEN_WITH_SCAN_RSP,
            FRIDGE_IDLE_WITH_SCAN_RSP,
            FRIDGE_POWER_COOL,
            FRIDGE_SETPOINT_36F,
            FRIDGE_420C,
            FRIDGE_IDLE,
        ):
            await inject_payload(hass, payload)
        await hass.async_block_till_done(wait_background_tasks=True)

    assert metadata_updates(mock_update_entry) == []
    assert (entry.title, dict(entry.data)) == title_and_data
    assert [event.data["action"] for event in device_events] == []
    assert single_device(hass, entry) == device
    assert get_state(hass, "sensor", "fridge_temperature").state is not None


async def test_entry_updated_once_per_learned_fact(hass: HomeAssistant) -> None:
    """Test the entry is written exactly once for each new piece of metadata."""
    await setup_unknown_appliance(hass)

    with patch.object(
        hass.config_entries,
        "async_update_entry",
        wraps=hass.config_entries.async_update_entry,
    ) as mock_update_entry:
        # The identity frame knows neither the type nor the serial tail.
        await inject_payload(hass, FRIDGE_420C)
        assert metadata_updates(mock_update_entry) == []

        # The first status frame brings the type.
        await inject_payload(hass, FRIDGE_IDLE)
        assert metadata_updates(mock_update_entry) == [
            {
                "data": {CONF_DEVICE_TYPE: 0x00, CONF_SERIAL_TAIL: None},
                "title": "Samsung Refrigerator",
            }
        ]

        # More frames of the same appliance change nothing.
        for payload in (FRIDGE_DOOR_OPEN, FRIDGE_420C, FRIDGE_IDLE, FRIDGE_POWER_COOL):
            await inject_payload(hass, payload)
        assert len(metadata_updates(mock_update_entry)) == 1

        # The scan response brings the serial tail.
        await inject_payload(hass, SCAN_RSP)
        assert metadata_updates(mock_update_entry)[1:] == [
            {
                "data": {CONF_DEVICE_TYPE: 0x00, CONF_SERIAL_TAIL: "231A"},
                "title": "Samsung Refrigerator (231A)",
            }
        ]

        # However the serial tail shows up again, it is already known.
        for payload in (
            FRIDGE_IDLE_WITH_SCAN_RSP,
            FRIDGE_420C_WITH_SCAN_RSP,
            FRIDGE_DOOR_OPEN,
            SCAN_RSP,
            FRIDGE_IDLE,
        ):
            await inject_payload(hass, payload)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert len(metadata_updates(mock_update_entry)) == 2


async def test_user_title_update_only_writes_data(hass: HomeAssistant) -> None:
    """Test the title is not part of the update when the user renamed the entry."""
    entry = await setup_unknown_appliance(hass, title="Kitchen Fridge")

    with patch.object(
        hass.config_entries,
        "async_update_entry",
        wraps=hass.config_entries.async_update_entry,
    ) as mock_update_entry:
        await inject_payload(hass, FRIDGE_IDLE_WITH_SCAN_RSP)

    assert metadata_updates(mock_update_entry) == [
        {"data": {CONF_DEVICE_TYPE: 0x00, CONF_SERIAL_TAIL: "231A"}}
    ]
    assert entry.title == "Kitchen Fridge"


async def test_single_device_for_the_appliance(hass: HomeAssistant) -> None:
    """Test one device is registered, identified by the Bluetooth address."""
    entry = await setup_entry(hass)
    for payload in (FRIDGE_420C, FRIDGE_IDLE, SCAN_RSP, FRIDGE_DOOR_OPEN):
        await inject_payload(hass, payload)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    await inject_payload(hass, FRIDGE_IDLE)

    device_registry = dr.async_get(hass)
    device = single_device(hass, entry)
    assert device.identifiers == {(bluetooth.DOMAIN, FRIDGE_ADDRESS)}
    assert device.connections == {(dr.CONNECTION_BLUETOOTH, FRIDGE_ADDRESS)}
    assert device.manufacturer == "Samsung"
    assert device.model == "Refrigerator"
    assert device.name == "Samsung Refrigerator (231A)"
    assert device.config_entry_id == entry.entry_id
    assert device.via_device_id is None

    # Nothing else in the registry refers to the appliance.
    assert [
        other.id
        for other in device_registry.devices
        if any(FRIDGE_ADDRESS in pair for pair in other.identifiers | other.connections)
    ] == [device.id]
    # Every entity of the entry, enabled or not, belongs to that device.
    entities = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    assert len(entities) == 11
    assert {entity.device_id for entity in entities} == {device.id}


async def test_device_type_change_resets_retained_state(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Test another appliance type on the same address starts from scratch."""
    entry = await setup_entry(hass)
    coordinator = entry.runtime_data
    appliance = coordinator.appliance
    await inject_payload(hass, FRIDGE_IDLE)
    assert appliance.temperatures == {
        "fridge": CompartmentTemp(37, "F"),
        "freezer": CompartmentTemp(0, "F"),
    }
    assert appliance.zones == ["fridge", "freezer"]
    assert appliance.has_door is True
    assert appliance.has_quick_control_alert is True

    await inject_payload(hass, WASHER_RUNNING)

    assert error_records(caplog) == []
    assert coordinator.last_update_success is True
    assert coordinator.available is True
    assert appliance.device_type_name == "WASHER"
    assert appliance.temperatures == {}
    assert appliance.zones == []
    assert appliance.has_door is False
    assert appliance.has_quick_control_alert is False
    assert appliance.door_open is None
    assert appliance.has_extended_fields is True
    assert dict(entry.data) == {CONF_DEVICE_TYPE: 0x20, CONF_SERIAL_TAIL: "231A"}
    assert entry.title == "Samsung Washer (231A)"
    device = single_device(hass, entry)
    assert device.name == "Samsung Washer (231A)"
    assert device.model == "Washer"
    assert get_state(hass, "sensor", "operation_status").state == "running"
    assert get_state(hass, "binary_sensor", "power").state == STATE_ON

    # Back to a refrigerator whose fridge temperature is hidden by Power Cool:
    # the temperature from before the change must not come back.
    await inject_payload(hass, FRIDGE_POWER_COOL)

    assert error_records(caplog) == []
    assert appliance.device_type_name == "REFRIGERATOR"
    assert appliance.temperatures == {"freezer": CompartmentTemp(0, "F")}
    assert appliance.temperature("fridge") is None
    assert appliance.has_extended_fields is False
    assert appliance.operation_status is None
    assert dict(entry.data) == {CONF_DEVICE_TYPE: 0x00, CONF_SERIAL_TAIL: "231A"}
    assert entry.title == "Samsung Refrigerator (231A)"
    assert single_device(hass, entry).model == "Refrigerator"
    assert get_state(hass, "binary_sensor", "power_cool").state == STATE_ON
    assert entry.state is ConfigEntryState.LOADED


async def test_same_type_keeps_retained_state(hass: HomeAssistant) -> None:
    """Test frames of the same appliance type keep the remembered temperature."""
    entry = await setup_entry(hass)
    appliance = entry.runtime_data.appliance
    await inject_payload(hass, FRIDGE_IDLE)

    await inject_payload(hass, FRIDGE_POWER_COOL)

    assert appliance.power_cool is True
    assert appliance.temperatures == {
        "fridge": CompartmentTemp(37, "F"),
        "freezer": CompartmentTemp(0, "F"),
    }
    assert get_state(hass, "binary_sensor", "power_cool").state == STATE_ON


def _random_tlv_status(rng: random.Random) -> bytes:
    """Build a refrigerator status frame from plausible and broken TLV records."""
    records = bytearray()
    record_count = rng.randrange(7)
    for _ in range(record_count):
        tag = rng.choice((0x01, 0x01, 0x02, 0x03, 0x04, rng.randrange(256)))
        value = rng.randbytes(rng.choice((1, 3, rng.randrange(5))))
        if tag == 0x01 and len(value) == 3 and rng.random() < 0.7:
            value = bytes(
                (rng.randrange(4), rng.randrange(256), rng.choice((0x12, 0x22)))
            )
        length = len(value) if rng.random() < 0.85 else rng.randrange(256)
        records += bytes((tag, length)) + value
    count = record_count if rng.random() < 0.7 else rng.randrange(256)
    return (
        STATUS_PREFIX
        + bytes((rng.choice((0x00, 0x09, 0x10, 0x81)), rng.randrange(3), count))
        + bytes(records)
        + b"\xff" * rng.randrange(4)
    )


def _random_advertisements(kind: str, count: int = 300) -> list[dict[str, Any]]:
    """Return a reproducible stream of pseudo-random advertisements."""
    rng = random.Random(1234)
    known_types = [int(device_type) for device_type in DaDeviceType]
    advertisements: list[dict[str, Any]] = []
    previous: bytes | None = None
    while len(advertisements) < count:
        body = rng.randbytes(rng.randrange(41))
        raw: bytes | None = None
        if kind == "no_prefix":
            payload = body
        elif kind == "status_prefix":
            payload = STATUS_PREFIX + body
        elif kind == "identity_prefix":
            payload = IDENTITY_PREFIX + body
        elif kind == "status_known_types":
            payload = (
                STATUS_PREFIX
                + bytes((rng.choice(known_types), rng.choice((0, 1, 2, 0xFF))))
                + body
            )
        elif kind == "refrigerator_tlv":
            payload = _random_tlv_status(rng)
        else:
            payload = body
            structure = manufacturer_structure(
                rng.choice((STATUS_PREFIX, IDENTITY_PREFIX, b"")) + body
            )
            raw = (
                rng.randbytes(rng.choice((0, 0, 3)))
                + structure
                + rng.randbytes(rng.randrange(12))
            )
            raw = raw[: rng.randrange(len(raw) + 1)]
        if payload == previous:
            # The Bluetooth manager drops an unchanged advertisement.
            continue
        previous = payload
        advertisements.append({"payload": payload, "raw": raw})
    return advertisements


@pytest.mark.parametrize(
    "kind",
    [
        "no_prefix",
        "status_prefix",
        "identity_prefix",
        "status_known_types",
        "refrigerator_tlv",
        "raw_advertising_data",
    ],
)
async def test_update_method_never_raises(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture, kind: str
) -> None:
    """Test arbitrary bytes are survived by the coordinator and the entities."""
    entry = await setup_entry(hass)
    coordinator = entry.runtime_data
    await inject_payload(hass, FRIDGE_IDLE)
    delivered = 0

    @callback
    def _async_count(
        service_info: BluetoothServiceInfoBleak, change: BluetoothChange
    ) -> None:
        nonlocal delivered
        delivered += 1

    bluetooth.async_register_callback(
        hass,
        _async_count,
        BluetoothCallbackMatcher(address=FRIDGE_ADDRESS, connectable=False),
        BluetoothScanningMode.PASSIVE,
    )
    delivered = 0  # registering replays the last advertisement
    advertisements = _random_advertisements(kind)

    for advertisement in advertisements:
        inject_service_info(hass, make_service_info(**advertisement))
        await hass.async_block_till_done()
        assert coordinator.last_update_success is True, advertisement

    assert delivered == len(advertisements)
    assert error_records(caplog) == []
    assert coordinator.available is True
    assert entry.state is ConfigEntryState.LOADED
    assert single_device(hass, entry).manufacturer == "Samsung"

    # The appliance is still followed afterwards.
    await inject_payload(hass, FRIDGE_DOOR_OPEN)
    assert get_state(hass, "binary_sensor", "door").state == STATE_ON
    await inject_payload(hass, FRIDGE_IDLE)
    assert get_state(hass, "binary_sensor", "door").state == STATE_OFF
    assert error_records(caplog) == []


async def test_washer_metadata(hass: HomeAssistant) -> None:
    """Test a washer completes its entry like a refrigerator does."""
    entry = await setup_unknown_appliance(hass, address=WASHER_ADDRESS)

    await inject_payload(hass, WASHER_RUNNING, address=WASHER_ADDRESS)

    assert dict(entry.data) == {CONF_DEVICE_TYPE: 0x20, CONF_SERIAL_TAIL: None}
    assert entry.title == "Samsung Washer"
    device = single_device(hass, entry)
    assert device.name == "Samsung Washer"
    assert device.model == "Washer"
    assert device.identifiers == {(bluetooth.DOMAIN, WASHER_ADDRESS)}

    await inject_payload(hass, WASHER_FINISHED + SCAN_RSP, address=WASHER_ADDRESS)

    assert dict(entry.data) == {CONF_DEVICE_TYPE: 0x20, CONF_SERIAL_TAIL: "231A"}
    assert entry.title == "Samsung Washer (231A)"
    assert single_device(hass, entry).name == "Samsung Washer (231A)"
    assert (
        get_state(hass, "sensor", "operation_status", WASHER_ADDRESS).state == "ready"
    )
