"""Tests for the appliances that do not use the refrigerator's own frames.

Washers, dryers, ovens, air conditioners, robot vacuums and the like broadcast
positional status bytes. No capture of such an appliance exists, so the frames
here are built from the wire tables of the research package and cross-checked
against the synthetic frames in ``tests/__init__.py``.
"""

from collections.abc import Generator
import logging
from unittest.mock import patch

import pytest

from custom_components.samsung_ble.const import (
    CONF_DEVICE_TYPE,
    CONF_SERIAL_TAIL,
    DOMAIN,
)
from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.components.sensor import ATTR_OPTIONS, SensorDeviceClass
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    ATTR_DEVICE_CLASS,
    ATTR_UNIT_OF_MEASUREMENT,
    PERCENTAGE,
    STATE_OFF,
    STATE_ON,
    STATE_UNKNOWN,
    EntityCategory,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM

from . import (
    AIR_PURIFIER_OFF,
    AIR_PURIFIER_ON,
    FRIDGE_420C,
    FRIDGE_CELSIUS,
    FRIDGE_DOOR_OPEN,
    FRIDGE_IDLE,
    FRIDGE_POWER_COOL,
    OVEN_COOKING,
    OVEN_STANDBY,
    ROBOT_VACUUM_CLEANING,
    ROBOT_VACUUM_DOCKED,
    SCAN_RSP,
    WASHER_FINISHED,
    WASHER_RUNNING,
)
from .common import inject_payload, setup_entry
from .helpers import MockConfigEntry

ADDRESS = "C0:FF:EE:20:00:01"

REFRIGERATOR = 0x00
CUBE_REFRIGERATOR = 0x09
KIMCHI_REFRIGERATOR = 0x10
WASHER = 0x20
COMBO = 0x28
DRYER = 0x30
AIR_DRESSER = 0x38
SHOE_CARE = 0x39
MICROPLASTIC_FILTER = 0x3A
DISHWASHER = 0x40
RANGE = 0x50
OVEN = 0x51
MICROWAVE = 0x52
COOKTOP = 0x53
AIR_CONDITIONER = 0x60
SYSTEM_AIR_CONDITIONER = 0x61
AIR_PURIFIER = 0x70
AIR_PURIFIER_HUMIDIFIER = 0x71
AIR_SENSOR = 0x75
DEHUMIDIFIER = 0x77
HOOD = 0x78
ROBOT_VACUUM = 0x80
WINE_CELLAR = 0x81
WATER_PURIFIER = 0x90
UNKNOWN_TYPE = 0xEE

# Entity keys, i.e. the part of the unique id that follows the address.
BINARY_SENSOR_KEYS = frozenset(
    {
        "cooking",
        "door",
        "power",
        "power_cool",
        "power_freeze",
        "quick_control_alert",
        "smart_control",
        "smartthings_onboarded",
    }
)
# Created for every appliance as soon as a status frame was decoded.
STATUS_DIAGNOSTIC_KEYS = frozenset({"signal_strength", "device_type"})
# Created once an identity frame was decoded.
IDENTITY_KEYS = frozenset({"setup_id", "wifi_mac", "smartthings_onboarded"})
DISABLED_BY_DEFAULT_KEYS = (
    STATUS_DIAGNOSTIC_KEYS | IDENTITY_KEYS | {"quick_control_alert"}
)
REFRIGERATOR_KEYS = frozenset(
    {
        "door",
        "flexzone_temperature",
        "freezer_temperature",
        "fridge_temperature",
        "power_cool",
        "power_freeze",
        "quick_control_alert",
    }
)

LAUNDRY_BASE_KEYS = frozenset({"operation_status", "remaining_time", "smart_control"})
LAUNDRY_EXTENDED_KEYS = LAUNDRY_BASE_KEYS | {"progress", "cycle_phase", "power"}
COOKING_KEYS = frozenset({"cooking", "cooking_state"})
OVEN_KEYS = COOKING_KEYS | {"cavity_type"}
COOKTOP_KEYS = COOKING_KEYS | {"smart_control"}
AIR_KEYS = frozenset({"power"})
ROBOT_VACUUM_KEYS = frozenset({"vacuum_state", "charging_state"})
# What the hardware-captured refrigerator frames produce.
TLV_KEYS = frozenset(
    {
        "door",
        "freezer_temperature",
        "fridge_temperature",
        "power_cool",
        "power_freeze",
        "quick_control_alert",
    }
)
NO_KEYS: frozenset[str] = frozenset()

OPERATION_STATUS_OPTIONS = ["ready", "paused", "running"]
CYCLE_PHASE_OPTIONS = ["none", "delay_wash", "finished"]
COOKING_STATE_OPTIONS = ["standby", "cooking"]
CAVITY_TYPE_OPTIONS = ["single_cavity", "multi_cavity"]
VACUUM_STATE_OPTIONS = [
    "cleaning_available",
    "cleaning_active",
    "start_disabled",
    "stop_disabled",
]
CHARGING_STATE_OPTIONS = ["return_to_charge_available", "charging_or_docked"]


def status_frame(type_id: int, version: int, *status: int) -> bytes:
    """Build a ``42 1f`` payload, padded with 0xFF to 24 bytes like the radio does."""
    return bytes((0x42, 0x1F, type_id, version, *status)).ljust(24, b"\xff")


def laundry_fields(
    version: int,
    *,
    hours: int = 1,
    minutes: int = 25,
    operation: int = 0x0F,
    smart_control: int = 0x0F,
    power: int = 0x0F,
    progress: int = 42,
    phase: int = 0x00,
) -> list[int]:
    """Return the laundry status bytes; the last three exist from version 1."""
    fields = [hours, minutes, operation, smart_control]
    if version >= 1:
        fields += [power, progress, phase]
    return fields


def laundry_frame(type_id: int = WASHER, version: int = 1, **fields: int) -> bytes:
    """Build the status frame of a washer, dryer, AirDresser or dishwasher."""
    return status_frame(type_id, version, *laundry_fields(version, **fields))


def combo_frame(version: int = 1, **fields: int) -> bytes:
    """Build a washer dryer combo frame: main type, sub-version, then the fields."""
    return status_frame(
        COMBO, version, WASHER, version, *laundry_fields(version, **fields)
    )


def as_type(frame: bytes, type_id: int) -> bytes:
    """Re-label a status frame as coming from another appliance type."""
    return frame[:2] + bytes([type_id]) + frame[3:]


async def setup_appliance(
    hass: HomeAssistant, type_id: int, name: str
) -> MockConfigEntry:
    """Set up an entry the way discovery creates it for a known appliance type."""
    return await setup_entry(
        hass,
        address=ADDRESS,
        title=f"Samsung {name}",
        device_type=type_id,
        serial_tail=None,
    )


async def setup_identity_only(
    hass: HomeAssistant, title: str = "Samsung Appliance"
) -> MockConfigEntry:
    """Set up an entry that was discovered before its appliance type was known."""
    return await setup_entry(
        hass, address=ADDRESS, title=title, device_type=None, serial_tail=None
    )


async def inject(hass: HomeAssistant, payload: bytes) -> None:
    """Deliver one manufacturer payload of the appliance under test."""
    await inject_payload(hass, payload, address=ADDRESS)


def registry_entries(
    hass: HomeAssistant, entry: MockConfigEntry
) -> dict[str, er.RegistryEntry]:
    """Return the registered entities of a config entry, by entity key."""
    entries = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    prefix = f"{ADDRESS}-"
    assert all(item.unique_id.startswith(prefix) for item in entries)
    return {item.unique_id.removeprefix(prefix): item for item in entries}


def entity_keys(hass: HomeAssistant, entry: MockConfigEntry) -> set[str]:
    """Return the keys of every registered entity, enabled or not."""
    return set(registry_entries(hass, entry))


def functional_keys(hass: HomeAssistant, entry: MockConfigEntry) -> set[str]:
    """Return the keys of the entities that are not diagnostic."""
    return {
        key
        for key, item in registry_entries(hass, entry).items()
        if item.entity_category is None
    }


def entity_id_of(hass: HomeAssistant, key: str) -> str:
    """Return the entity id that belongs to an entity key."""
    platform = "binary_sensor" if key in BINARY_SENSOR_KEYS else "sensor"
    entity_id = er.async_get(hass).async_get_entity_id(
        platform, DOMAIN, f"{ADDRESS}-{key}"
    )
    assert entity_id is not None, f"no {platform} entity for {key!r}"
    return entity_id


def get_state(hass: HomeAssistant, key: str) -> State:
    """Return the state of the entity that belongs to an entity key."""
    state = hass.states.get(entity_id_of(hass, key))
    assert state is not None, f"{key!r} has no state"
    return state


def states_of(hass: HomeAssistant, *keys: str) -> dict[str, str]:
    """Return the state strings of several entities, by entity key."""
    return {key: get_state(hass, key).state for key in keys}


def get_device(hass: HomeAssistant, entry: MockConfigEntry) -> dr.DeviceEntry:
    """Return the only device of a config entry."""
    devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert len(devices) == 1
    return devices[0]


def assert_no_errors(caplog: pytest.LogCaptureFixture) -> None:
    """Assert that decoding and writing states logged no error."""
    errors = [
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.ERROR
    ]
    assert not errors


# Every appliance type of the protocol: type id, user-facing name, state of the
# "Appliance type" sensor, a representative frame and the entities it creates
# besides the diagnostic ones.
APPLIANCES: list[tuple[int, str, str, bytes, frozenset[str]]] = [
    (REFRIGERATOR, "Refrigerator", "refrigerator", FRIDGE_IDLE, TLV_KEYS),
    (
        CUBE_REFRIGERATOR,
        "Cube Refrigerator",
        "cube_refrigerator",
        as_type(FRIDGE_IDLE, CUBE_REFRIGERATOR),
        TLV_KEYS,
    ),
    (
        KIMCHI_REFRIGERATOR,
        "Kimchi Refrigerator",
        "kimchi_refrigerator",
        as_type(FRIDGE_IDLE, KIMCHI_REFRIGERATOR),
        TLV_KEYS,
    ),
    (WASHER, "Washer", "washer", WASHER_RUNNING, LAUNDRY_EXTENDED_KEYS),
    (
        COMBO,
        "Washer Dryer Combo",
        "composite_device",
        combo_frame(),
        LAUNDRY_EXTENDED_KEYS,
    ),
    (DRYER, "Dryer", "dryer", laundry_frame(DRYER), LAUNDRY_EXTENDED_KEYS),
    (
        AIR_DRESSER,
        "AirDresser",
        "air_dresser",
        laundry_frame(AIR_DRESSER),
        LAUNDRY_EXTENDED_KEYS,
    ),
    (
        SHOE_CARE,
        "Shoe Care",
        "shoe_management_device",
        status_frame(SHOE_CARE, 0, 0x01, 0x02),
        NO_KEYS,
    ),
    (
        MICROPLASTIC_FILTER,
        "Microplastic Filter",
        "microplastic_filter",
        status_frame(MICROPLASTIC_FILTER, 0, 0x0F),
        NO_KEYS,
    ),
    (
        DISHWASHER,
        "Dishwasher",
        "dishwasher",
        laundry_frame(DISHWASHER),
        LAUNDRY_EXTENDED_KEYS,
    ),
    (RANGE, "Range", "range", status_frame(RANGE, 1, 0x02, 0x02), OVEN_KEYS),
    (OVEN, "Oven", "oven", OVEN_COOKING, OVEN_KEYS),
    (
        MICROWAVE,
        "Microwave",
        "microwave",
        status_frame(MICROWAVE, 0, 0x02),
        COOKING_KEYS,
    ),
    (
        COOKTOP,
        "Cooktop",
        "cook_top",
        status_frame(COOKTOP, 0, 0x02, 0x0F),
        COOKTOP_KEYS,
    ),
    (
        AIR_CONDITIONER,
        "Air Conditioner",
        "air_conditioner",
        status_frame(AIR_CONDITIONER, 0, 0x81),
        AIR_KEYS,
    ),
    (
        SYSTEM_AIR_CONDITIONER,
        "System Air Conditioner",
        "system_air_conditioner",
        status_frame(SYSTEM_AIR_CONDITIONER, 0, 0x81),
        AIR_KEYS,
    ),
    (AIR_PURIFIER, "Air Purifier", "air_purifier", AIR_PURIFIER_ON, AIR_KEYS),
    (
        AIR_PURIFIER_HUMIDIFIER,
        "Air Purifier Humidifier",
        "air_purify_humidifier",
        status_frame(AIR_PURIFIER_HUMIDIFIER, 0, 0x81),
        AIR_KEYS,
    ),
    (
        AIR_SENSOR,
        "Air Sensor",
        "air_sensor",
        status_frame(AIR_SENSOR, 0, 0x81),
        NO_KEYS,
    ),
    (
        DEHUMIDIFIER,
        "Dehumidifier",
        "dehumidifier",
        status_frame(DEHUMIDIFIER, 0, 0x81),
        AIR_KEYS,
    ),
    (HOOD, "Hood", "hood", status_frame(HOOD, 0, 0x02, 0x0F), NO_KEYS),
    (
        ROBOT_VACUUM,
        "Robot Vacuum",
        "robot_vacuum",
        ROBOT_VACUUM_CLEANING,
        ROBOT_VACUUM_KEYS,
    ),
    (
        WINE_CELLAR,
        "Wine Cellar",
        "wine_cellar",
        as_type(FRIDGE_IDLE, WINE_CELLAR),
        TLV_KEYS,
    ),
    (
        WATER_PURIFIER,
        "Water Purifier",
        "water_purifier",
        status_frame(WATER_PURIFIER, 0, 0x81, 0x80),
        NO_KEYS,
    ),
]
APPLIANCE_IDS = [appliance[2] for appliance in APPLIANCES]
ALL_APPLIANCES = pytest.mark.parametrize(
    ("type_id", "name", "type_state", "frame", "expected_keys"),
    APPLIANCES,
    ids=APPLIANCE_IDS,
)

LAUNDRY_TYPES = [
    pytest.param(WASHER, "Washer", "samsung_washer", id="washer"),
    pytest.param(DRYER, "Dryer", "samsung_dryer", id="dryer"),
    pytest.param(AIR_DRESSER, "AirDresser", "samsung_airdresser", id="air_dresser"),
    pytest.param(DISHWASHER, "Dishwasher", "samsung_dishwasher", id="dishwasher"),
]


@pytest.fixture
def entity_registry_enabled_by_default() -> Generator[None]:
    """Enable the entities that are disabled by default, as Home Assistant core does.

    pytest-homeassistant-custom-component does not ship this core fixture.
    """
    with patch(
        "homeassistant.helpers.entity.Entity.entity_registry_enabled_default",
        return_value=True,
    ):
        yield


# -- frame builders ------------------------------------------------------------


@pytest.mark.parametrize(
    ("built", "reference"),
    [
        pytest.param(laundry_frame(), WASHER_RUNNING, id="washer_running"),
        pytest.param(
            laundry_frame(hours=0, minutes=0, operation=0x00, progress=100, phase=0xC2),
            WASHER_FINISHED,
            id="washer_finished",
        ),
        pytest.param(
            status_frame(OVEN, 1, 0x02, 0x02), OVEN_COOKING, id="oven_cooking"
        ),
        pytest.param(
            status_frame(OVEN, 1, 0x01, 0x02), OVEN_STANDBY, id="oven_standby"
        ),
        pytest.param(
            status_frame(AIR_PURIFIER, 0, 0x81), AIR_PURIFIER_ON, id="air_purifier_on"
        ),
        pytest.param(
            status_frame(AIR_PURIFIER, 0, 0x80), AIR_PURIFIER_OFF, id="air_purifier_off"
        ),
        pytest.param(
            status_frame(ROBOT_VACUUM, 0, 0x80, 0x80),
            ROBOT_VACUUM_CLEANING,
            id="robot_vacuum_cleaning",
        ),
        pytest.param(
            status_frame(ROBOT_VACUUM, 0, 0x81, 0x00),
            ROBOT_VACUUM_DOCKED,
            id="robot_vacuum_docked",
        ),
    ],
)
def test_frame_builders_match_reference_frames(built: bytes, reference: bytes) -> None:
    """The frames built in this module agree with the shared reference frames."""
    assert built == reference
    assert len(built) == 24


# -- every appliance -----------------------------------------------------------


@ALL_APPLIANCES
async def test_entities_and_device(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    type_id: int,
    name: str,
    type_state: str,
    frame: bytes,
    expected_keys: frozenset[str],
) -> None:
    """Each appliance type creates exactly its own entities on one device."""
    entry = await setup_appliance(hass, type_id, name)
    assert entity_keys(hass, entry) == set()

    await inject(hass, frame)

    entries = registry_entries(hass, entry)
    assert set(entries) == expected_keys | STATUS_DIAGNOSTIC_KEYS
    if expected_keys is not TLV_KEYS:
        assert not set(entries) & REFRIGERATOR_KEYS
    assert {
        key for key, item in entries.items() if item.disabled_by is not None
    } == set(entries) & DISABLED_BY_DEFAULT_KEYS
    for key, item in entries.items():
        assert item.platform == DOMAIN
        assert item.has_entity_name is True
        state = hass.states.get(item.entity_id)
        assert (state is None) is (key in DISABLED_BY_DEFAULT_KEYS)

    device = get_device(hass, entry)
    assert device.manufacturer == "Samsung"
    assert device.model == name
    assert device.name == f"Samsung {name}"
    assert (dr.CONNECTION_BLUETOOTH, ADDRESS) in device.connections
    assert {item.device_id for item in entries.values()} == {device.id}

    assert entry.title == f"Samsung {name}"
    assert entry.data == {CONF_DEVICE_TYPE: type_id, CONF_SERIAL_TAIL: None}
    assert entry.state is ConfigEntryState.LOADED
    assert_no_errors(caplog)


@ALL_APPLIANCES
async def test_identity_only_entry_is_retitled(
    hass: HomeAssistant,
    type_id: int,
    name: str,
    type_state: str,
    frame: bytes,
    expected_keys: frozenset[str],
) -> None:
    """An entry discovered without a type is named once a status frame arrives."""
    entry = await setup_identity_only(hass)

    await inject(hass, frame)

    assert entry.title == f"Samsung {name}"
    assert entry.data == {CONF_DEVICE_TYPE: type_id, CONF_SERIAL_TAIL: None}
    device = get_device(hass, entry)
    assert device.name == f"Samsung {name}"
    assert device.model == name
    assert device.manufacturer == "Samsung"
    assert entity_keys(hass, entry) == expected_keys | STATUS_DIAGNOSTIC_KEYS


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
@ALL_APPLIANCES
async def test_device_type_sensor(
    hass: HomeAssistant,
    type_id: int,
    name: str,
    type_state: str,
    frame: bytes,
    expected_keys: frozenset[str],
) -> None:
    """The diagnostic appliance type sensor names the type of every appliance."""
    entry = await setup_appliance(hass, type_id, name)

    await inject(hass, frame)

    state = get_state(hass, "device_type")
    assert state.state == type_state
    assert state.attributes[ATTR_DEVICE_CLASS] == SensorDeviceClass.ENUM
    assert type_state in state.attributes[ATTR_OPTIONS]
    assert len(state.attributes[ATTR_OPTIONS]) == len(APPLIANCES)
    assert (
        registry_entries(hass, entry)["device_type"].entity_category
        is EntityCategory.DIAGNOSTIC
    )
    assert get_state(hass, "signal_strength").state == "-60"


# -- washer --------------------------------------------------------------------


async def test_washer_running(hass: HomeAssistant) -> None:
    """A running washer reports its cycle on six entities."""
    await setup_appliance(hass, WASHER, "Washer")

    await inject(hass, WASHER_RUNNING)

    state = hass.states.get("sensor.samsung_washer_operation_status")
    assert state is not None
    assert state.state == "running"
    assert state.attributes[ATTR_DEVICE_CLASS] == SensorDeviceClass.ENUM
    assert state.attributes[ATTR_OPTIONS] == OPERATION_STATUS_OPTIONS

    state = hass.states.get("sensor.samsung_washer_remaining_time")
    assert state is not None
    assert state.state == "85"
    assert state.attributes[ATTR_DEVICE_CLASS] == SensorDeviceClass.DURATION
    assert state.attributes[ATTR_UNIT_OF_MEASUREMENT] == UnitOfTime.MINUTES

    state = hass.states.get("sensor.samsung_washer_progress")
    assert state is not None
    assert state.state == "42"
    assert state.attributes[ATTR_UNIT_OF_MEASUREMENT] == PERCENTAGE
    assert ATTR_DEVICE_CLASS not in state.attributes

    state = hass.states.get("sensor.samsung_washer_cycle_phase")
    assert state is not None
    assert state.state == "none"
    assert state.attributes[ATTR_DEVICE_CLASS] == SensorDeviceClass.ENUM
    assert state.attributes[ATTR_OPTIONS] == CYCLE_PHASE_OPTIONS

    state = hass.states.get("binary_sensor.samsung_washer_power")
    assert state is not None
    assert state.state == STATE_ON
    assert state.attributes[ATTR_DEVICE_CLASS] == BinarySensorDeviceClass.POWER

    state = hass.states.get("binary_sensor.samsung_washer_smart_control")
    assert state is not None
    assert state.state == STATE_ON
    assert ATTR_DEVICE_CLASS not in state.attributes


async def test_washer_entity_ids_follow_the_unique_ids(hass: HomeAssistant) -> None:
    """Entity ids are the device name plus the translated entity name."""
    entry = await setup_appliance(hass, WASHER, "Washer")

    await inject(hass, WASHER_RUNNING)

    assert {
        key: item.entity_id for key, item in registry_entries(hass, entry).items()
    } == {
        "cycle_phase": "sensor.samsung_washer_cycle_phase",
        "device_type": "sensor.samsung_washer_appliance_type",
        "operation_status": "sensor.samsung_washer_operation_status",
        "power": "binary_sensor.samsung_washer_power",
        "progress": "sensor.samsung_washer_progress",
        "remaining_time": "sensor.samsung_washer_remaining_time",
        "signal_strength": "sensor.samsung_washer_signal_strength",
        "smart_control": "binary_sensor.samsung_washer_smart_control",
    }


async def test_washer_cycle_transitions(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """A cycle goes from running over paused to finished."""
    await setup_appliance(hass, WASHER, "Washer")
    keys = ("operation_status", "remaining_time", "progress", "cycle_phase", "power")

    await inject(hass, WASHER_RUNNING)
    assert states_of(hass, *keys) == {
        "operation_status": "running",
        "remaining_time": "85",
        "progress": "42",
        "cycle_phase": "none",
        "power": STATE_ON,
    }

    await inject(hass, laundry_frame(operation=0x05))
    assert states_of(hass, *keys) == {
        "operation_status": "paused",
        "remaining_time": "85",
        "progress": "42",
        "cycle_phase": "none",
        "power": STATE_ON,
    }

    await inject(hass, laundry_frame(minutes=3, hours=0, progress=97))
    assert states_of(hass, *keys) == {
        "operation_status": "running",
        "remaining_time": "3",
        "progress": "97",
        "cycle_phase": "none",
        "power": STATE_ON,
    }

    await inject(hass, WASHER_FINISHED)
    assert states_of(hass, *keys) == {
        "operation_status": "ready",
        "remaining_time": "0",
        "progress": "100",
        "cycle_phase": "finished",
        "power": STATE_ON,
    }

    # Switched off after the cycle, then a delayed start is programmed.
    await inject(hass, laundry_frame(hours=0, minutes=0, operation=0x00, power=0x05))
    assert get_state(hass, "power").state == STATE_OFF
    assert get_state(hass, "cycle_phase").state == "none"

    await inject(hass, laundry_frame(hours=3, minutes=0, operation=0x00, phase=0x10))
    assert states_of(hass, *keys) == {
        "operation_status": "ready",
        "remaining_time": "180",
        "progress": "42",
        "cycle_phase": "delay_wash",
        "power": STATE_ON,
    }
    assert_no_errors(caplog)


@pytest.mark.parametrize(
    ("fields", "key", "expected"),
    [
        # Operation status
        ({"operation": 0x00}, "operation_status", "ready"),
        ({"operation": 0x05}, "operation_status", "paused"),
        ({"operation": 0x0F}, "operation_status", "running"),
        ({"operation": 0x01}, "operation_status", STATE_UNKNOWN),
        ({"operation": 0xF0}, "operation_status", STATE_UNKNOWN),
        ({"operation": 0xFF}, "operation_status", STATE_UNKNOWN),
        # Remaining time: hours 0-24, minutes 0-59
        ({"hours": 0, "minutes": 0}, "remaining_time", "0"),
        ({"hours": 0, "minutes": 59}, "remaining_time", "59"),
        ({"hours": 1, "minutes": 25}, "remaining_time", "85"),
        ({"hours": 10, "minutes": 5}, "remaining_time", "605"),
        ({"hours": 24, "minutes": 0}, "remaining_time", "1440"),
        ({"hours": 25, "minutes": 0}, "remaining_time", STATE_UNKNOWN),
        ({"hours": 0, "minutes": 60}, "remaining_time", STATE_UNKNOWN),
        ({"hours": 1, "minutes": 0xFF}, "remaining_time", STATE_UNKNOWN),
        ({"hours": 0xFF, "minutes": 30}, "remaining_time", STATE_UNKNOWN),
        ({"hours": 0xFF, "minutes": 0xFF}, "remaining_time", STATE_UNKNOWN),
        # Smart Control
        ({"smart_control": 0x0F}, "smart_control", STATE_ON),
        ({"smart_control": 0xF0}, "smart_control", STATE_OFF),
        ({"smart_control": 0x00}, "smart_control", STATE_UNKNOWN),
        ({"smart_control": 0x05}, "smart_control", STATE_UNKNOWN),
        ({"smart_control": 0xFF}, "smart_control", STATE_UNKNOWN),
        # Power
        ({"power": 0x0F}, "power", STATE_ON),
        ({"power": 0x1F}, "power", STATE_ON),
        ({"power": 0x05}, "power", STATE_OFF),
        ({"power": 0xF1}, "power", STATE_OFF),
        ({"power": 0x00}, "power", STATE_UNKNOWN),
        ({"power": 0x80}, "power", STATE_UNKNOWN),
        ({"power": 0x81}, "power", STATE_UNKNOWN),
        ({"power": 0xF0}, "power", STATE_UNKNOWN),
        ({"power": 0xFF}, "power", STATE_UNKNOWN),
        # Progress percentage
        ({"progress": 0}, "progress", "0"),
        ({"progress": 1}, "progress", "1"),
        ({"progress": 100}, "progress", "100"),
        ({"progress": 101}, "progress", STATE_UNKNOWN),
        ({"progress": 0xC2}, "progress", STATE_UNKNOWN),
        ({"progress": 0xFF}, "progress", STATE_UNKNOWN),
        # Cycle phase
        ({"phase": 0x00}, "cycle_phase", "none"),
        ({"phase": 0x10}, "cycle_phase", "delay_wash"),
        ({"phase": 0xC2}, "cycle_phase", "finished"),
        ({"phase": 0x01}, "cycle_phase", STATE_UNKNOWN),
        ({"phase": 0x0F}, "cycle_phase", STATE_UNKNOWN),
        ({"phase": 0xFF}, "cycle_phase", STATE_UNKNOWN),
    ],
)
async def test_washer_field_decoding(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    fields: dict[str, int],
    key: str,
    expected: str,
) -> None:
    """Each washer status byte maps to its state; undocumented bytes are unknown."""
    await setup_appliance(hass, WASHER, "Washer")

    await inject(hass, laundry_frame(**fields))

    assert get_state(hass, key).state == expected
    # The other fields are not disturbed by one field being out of range.
    untouched = {
        "operation_status": "running",
        "remaining_time": "85",
        "smart_control": STATE_ON,
        "power": STATE_ON,
        "progress": "42",
        "cycle_phase": "none",
    }
    del untouched[key]
    assert states_of(hass, *untouched) == untouched
    assert_no_errors(caplog)


@pytest.mark.parametrize(
    "frame",
    [
        pytest.param(status_frame(WASHER, 1), id="only_padding"),
        pytest.param(
            status_frame(WASHER, 1, 0x63, 0x63, 0x63, 0x63, 0x63, 0x65, 0x63),
            id="undocumented_bytes",
        ),
        pytest.param(status_frame(WASHER, 1, *([0xAA] * 20)), id="full_of_garbage"),
    ],
)
async def test_washer_garbage_is_unknown(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture, frame: bytes
) -> None:
    """A washer frame without one valid field leaves every entity unknown."""
    entry = await setup_appliance(hass, WASHER, "Washer")
    await inject(hass, WASHER_RUNNING)

    await inject(hass, frame)

    assert states_of(hass, *LAUNDRY_EXTENDED_KEYS) == dict.fromkeys(
        LAUNDRY_EXTENDED_KEYS, STATE_UNKNOWN
    )
    assert entry.state is ConfigEntryState.LOADED
    assert_no_errors(caplog)

    # The next good frame is decoded again.
    await inject(hass, WASHER_FINISHED)
    assert get_state(hass, "cycle_phase").state == "finished"
    assert get_state(hass, "progress").state == "100"


async def test_washer_truncated_frame(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """A status frame that ends inside the status bytes never raises."""
    entry = await setup_appliance(hass, WASHER, "Washer")
    await inject(hass, WASHER_RUNNING)

    # Too short to even name the appliance type: nothing changes.
    for length in (2, 3):
        await inject(hass, WASHER_FINISHED[:length])
    assert states_of(hass, "operation_status", "remaining_time", "progress") == {
        "operation_status": "running",
        "remaining_time": "85",
        "progress": "42",
    }

    # No status bytes at all: nothing is known any more.
    await inject(hass, WASHER_FINISHED[:4])
    assert states_of(hass, *LAUNDRY_EXTENDED_KEYS) == dict.fromkeys(
        LAUNDRY_EXTENDED_KEYS, STATE_UNKNOWN
    )

    for length in (6, 8, 9, 10):
        await inject(hass, WASHER_FINISHED[:length])

    # The longest prefix carries time, status, Smart Control, power and progress.
    assert states_of(hass, *LAUNDRY_EXTENDED_KEYS) == {
        "operation_status": "ready",
        "remaining_time": "0",
        "smart_control": STATE_ON,
        "power": STATE_ON,
        "progress": "100",
        "cycle_phase": STATE_UNKNOWN,
    }
    assert entity_keys(hass, entry) == LAUNDRY_EXTENDED_KEYS | STATUS_DIAGNOSTIC_KEYS
    assert_no_errors(caplog)


# -- washer, dryer, AirDresser, dishwasher -------------------------------------


@pytest.mark.parametrize(("type_id", "name", "object_id"), LAUNDRY_TYPES)
@pytest.mark.parametrize("version", [1, 2])
async def test_laundry_appliances(
    hass: HomeAssistant, type_id: int, name: str, object_id: str, version: int
) -> None:
    """Dryers, AirDressers and dishwashers decode exactly like the washer."""
    entry = await setup_appliance(hass, type_id, name)

    await inject(
        hass,
        laundry_frame(
            type_id,
            version,
            hours=2,
            minutes=7,
            operation=0x05,
            smart_control=0xF0,
            power=0x1F,
            progress=64,
            phase=0x10,
        ),
    )

    assert entity_keys(hass, entry) == LAUNDRY_EXTENDED_KEYS | STATUS_DIAGNOSTIC_KEYS
    assert functional_keys(hass, entry) == LAUNDRY_EXTENDED_KEYS
    assert states_of(hass, *LAUNDRY_EXTENDED_KEYS) == {
        "operation_status": "paused",
        "remaining_time": "127",
        "smart_control": STATE_OFF,
        "power": STATE_ON,
        "progress": "64",
        "cycle_phase": "delay_wash",
    }
    assert hass.states.get(f"sensor.{object_id}_operation_status").state == "paused"
    assert hass.states.get(f"sensor.{object_id}_remaining_time").state == "127"
    assert hass.states.get(f"sensor.{object_id}_progress").state == "64"
    assert hass.states.get(f"sensor.{object_id}_cycle_phase").state == "delay_wash"
    assert hass.states.get(f"binary_sensor.{object_id}_power").state == STATE_ON
    assert (
        hass.states.get(f"binary_sensor.{object_id}_smart_control").state == STATE_OFF
    )
    device = get_device(hass, entry)
    assert device.name == f"Samsung {name}"
    assert device.model == name
    assert device.manufacturer == "Samsung"


@pytest.mark.parametrize(("type_id", "name", "object_id"), LAUNDRY_TYPES)
async def test_laundry_version_0_has_no_extended_entities(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    type_id: int,
    name: str,
    object_id: str,
) -> None:
    """Version 0 frames carry four fields; the other three come with version 1."""
    entry = await setup_appliance(hass, type_id, name)

    # The bytes after the four fields must be ignored, whatever they hold.
    await inject(hass, status_frame(type_id, 0, 0x01, 0x19, 0x0F, 0x0F, 0x0F, 42, 0xC2))

    assert entity_keys(hass, entry) == LAUNDRY_BASE_KEYS | STATUS_DIAGNOSTIC_KEYS
    assert states_of(hass, *LAUNDRY_BASE_KEYS) == {
        "operation_status": "running",
        "remaining_time": "85",
        "smart_control": STATE_ON,
    }
    for missing in ("progress", "cycle_phase"):
        assert hass.states.get(f"sensor.{object_id}_{missing}") is None
    assert hass.states.get(f"binary_sensor.{object_id}_power") is None

    await inject(hass, laundry_frame(type_id, 0, operation=0x05, smart_control=0xF0))
    assert entity_keys(hass, entry) == LAUNDRY_BASE_KEYS | STATUS_DIAGNOSTIC_KEYS
    assert states_of(hass, *LAUNDRY_BASE_KEYS) == {
        "operation_status": "paused",
        "remaining_time": "85",
        "smart_control": STATE_OFF,
    }

    # A version 1 frame brings the three extended entities.
    await inject(hass, laundry_frame(type_id, 1, progress=55, phase=0x10))
    assert entity_keys(hass, entry) == LAUNDRY_EXTENDED_KEYS | STATUS_DIAGNOSTIC_KEYS
    assert states_of(hass, *LAUNDRY_EXTENDED_KEYS) == {
        "operation_status": "running",
        "remaining_time": "85",
        "smart_control": STATE_ON,
        "power": STATE_ON,
        "progress": "55",
        "cycle_phase": "delay_wash",
    }

    # They stay when a version 0 frame follows, without inventing values.
    await inject(hass, laundry_frame(type_id, 0, hours=0, minutes=30))
    assert entity_keys(hass, entry) == LAUNDRY_EXTENDED_KEYS | STATUS_DIAGNOSTIC_KEYS
    assert states_of(hass, *LAUNDRY_EXTENDED_KEYS) == {
        "operation_status": "running",
        "remaining_time": "30",
        "smart_control": STATE_ON,
        "power": STATE_UNKNOWN,
        "progress": STATE_UNKNOWN,
        "cycle_phase": STATE_UNKNOWN,
    }
    assert_no_errors(caplog)


# -- washer dryer combo --------------------------------------------------------


async def test_combo_fields_are_shifted_by_the_composite_header(
    hass: HomeAssistant,
) -> None:
    """A combo puts two header bytes in front of the laundry fields."""
    entry = await setup_appliance(hass, COMBO, "Washer Dryer Combo")
    frame = bytes.fromhex("421f2801200101190f0f0f2a00ffffffffffffffffffffff")
    assert frame == combo_frame()

    await inject(hass, frame)

    assert entity_keys(hass, entry) == LAUNDRY_EXTENDED_KEYS | STATUS_DIAGNOSTIC_KEYS
    # Read without the shift this would be 32 h 01 min, i.e. out of range.
    assert states_of(hass, *LAUNDRY_EXTENDED_KEYS) == {
        "operation_status": "running",
        "remaining_time": "85",
        "smart_control": STATE_ON,
        "power": STATE_ON,
        "progress": "42",
        "cycle_phase": "none",
    }
    assert (
        hass.states.get("sensor.samsung_washer_dryer_combo_operation_status").state
        == "running"
    )
    assert (
        hass.states.get("binary_sensor.samsung_washer_dryer_combo_power").state
        == STATE_ON
    )
    device = get_device(hass, entry)
    assert device.name == "Samsung Washer Dryer Combo"
    assert device.model == "Washer Dryer Combo"


async def test_combo_cycle_transitions(hass: HomeAssistant) -> None:
    """A combo goes through the same cycle states as a washer."""
    await setup_appliance(hass, COMBO, "Washer Dryer Combo")
    keys = ("operation_status", "remaining_time", "progress", "cycle_phase", "power")

    await inject(hass, combo_frame(hours=2, minutes=0, progress=10))
    assert states_of(hass, *keys) == {
        "operation_status": "running",
        "remaining_time": "120",
        "progress": "10",
        "cycle_phase": "none",
        "power": STATE_ON,
    }

    await inject(hass, combo_frame(hours=2, minutes=0, progress=10, operation=0x05))
    assert get_state(hass, "operation_status").state == "paused"

    await inject(
        hass,
        combo_frame(hours=0, minutes=0, operation=0x00, progress=100, phase=0xC2),
    )
    assert states_of(hass, *keys) == {
        "operation_status": "ready",
        "remaining_time": "0",
        "progress": "100",
        "cycle_phase": "finished",
        "power": STATE_ON,
    }


async def test_combo_version_0_has_no_extended_entities(hass: HomeAssistant) -> None:
    """A version 0 combo only carries the four base fields of the first drum."""
    entry = await setup_appliance(hass, COMBO, "Washer Dryer Combo")

    await inject(hass, combo_frame(0, hours=0, minutes=45, smart_control=0xF0))

    assert entity_keys(hass, entry) == LAUNDRY_BASE_KEYS | STATUS_DIAGNOSTIC_KEYS
    assert states_of(hass, *LAUNDRY_BASE_KEYS) == {
        "operation_status": "running",
        "remaining_time": "45",
        "smart_control": STATE_OFF,
    }

    await inject(hass, combo_frame(1))
    assert entity_keys(hass, entry) == LAUNDRY_EXTENDED_KEYS | STATUS_DIAGNOSTIC_KEYS
    assert get_state(hass, "progress").state == "42"


@pytest.mark.parametrize(
    ("fields", "key", "expected"),
    [
        ({"hours": 24, "minutes": 0}, "remaining_time", "1440"),
        ({"hours": 25, "minutes": 0}, "remaining_time", STATE_UNKNOWN),
        ({"hours": 3, "minutes": 60}, "remaining_time", STATE_UNKNOWN),
        ({"operation": 0x28}, "operation_status", STATE_UNKNOWN),
        ({"smart_control": 0x01}, "smart_control", STATE_UNKNOWN),
        ({"power": 0xF1}, "power", STATE_OFF),
        ({"power": 0x20}, "power", STATE_UNKNOWN),
        ({"progress": 100}, "progress", "100"),
        ({"progress": 101}, "progress", STATE_UNKNOWN),
        ({"phase": 0xFF}, "cycle_phase", STATE_UNKNOWN),
    ],
)
async def test_combo_out_of_range_values(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    fields: dict[str, int],
    key: str,
    expected: str,
) -> None:
    """Out-of-range combo values are unknown, as they are for a washer."""
    await setup_appliance(hass, COMBO, "Washer Dryer Combo")

    await inject(hass, combo_frame(**fields))

    assert get_state(hass, key).state == expected
    assert_no_errors(caplog)


# -- oven, range, microwave, cooktop -------------------------------------------


@pytest.mark.parametrize(
    ("type_id", "name", "version", "expected_keys"),
    [
        pytest.param(OVEN, "Oven", 1, OVEN_KEYS, id="oven_v1"),
        pytest.param(OVEN, "Oven", 2, OVEN_KEYS, id="oven_v2"),
        pytest.param(OVEN, "Oven", 0, COOKING_KEYS, id="oven_v0"),
        pytest.param(RANGE, "Range", 1, OVEN_KEYS, id="range_v1"),
        pytest.param(RANGE, "Range", 0, COOKING_KEYS, id="range_v0"),
        pytest.param(MICROWAVE, "Microwave", 0, COOKING_KEYS, id="microwave_v0"),
        pytest.param(MICROWAVE, "Microwave", 1, COOKING_KEYS, id="microwave_v1"),
        pytest.param(COOKTOP, "Cooktop", 0, COOKTOP_KEYS, id="cooktop_v0"),
        pytest.param(COOKTOP, "Cooktop", 1, COOKTOP_KEYS, id="cooktop_v1"),
    ],
)
@pytest.mark.parametrize(
    ("state_byte", "cooking", "cooking_state"),
    [
        pytest.param(0x02, STATE_ON, "cooking", id="cooking"),
        pytest.param(0x01, STATE_OFF, "standby", id="standby"),
        pytest.param(0x00, STATE_UNKNOWN, STATE_UNKNOWN, id="byte_00"),
        pytest.param(0x0F, STATE_UNKNOWN, STATE_UNKNOWN, id="byte_0f"),
        pytest.param(0xFF, STATE_UNKNOWN, STATE_UNKNOWN, id="byte_ff"),
    ],
)
async def test_cooking_appliances(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    type_id: int,
    name: str,
    version: int,
    expected_keys: frozenset[str],
    state_byte: int,
    cooking: str,
    cooking_state: str,
) -> None:
    """Cooking appliances report whether they cook, on the entities of their type."""
    entry = await setup_appliance(hass, type_id, name)

    # 0x02 at the second byte is a cavity type for ovens and nothing for others.
    await inject(hass, status_frame(type_id, version, state_byte, 0x02))

    assert entity_keys(hass, entry) == expected_keys | STATUS_DIAGNOSTIC_KEYS

    state = get_state(hass, "cooking")
    assert state.state == cooking
    assert state.attributes[ATTR_DEVICE_CLASS] == BinarySensorDeviceClass.HEAT

    state = get_state(hass, "cooking_state")
    assert state.state == cooking_state
    assert state.attributes[ATTR_DEVICE_CLASS] == SensorDeviceClass.ENUM
    assert state.attributes[ATTR_OPTIONS] == COOKING_STATE_OPTIONS

    object_id = f"samsung_{name.lower()}"
    assert entity_id_of(hass, "cooking") == f"binary_sensor.{object_id}_cooking"
    assert entity_id_of(hass, "cooking_state") == f"sensor.{object_id}_cooking_state"
    device = get_device(hass, entry)
    assert device.name == f"Samsung {name}"
    assert device.model == name
    assert_no_errors(caplog)


async def test_oven_cooking_transitions(hass: HomeAssistant) -> None:
    """An oven switches between standby and cooking."""
    await setup_appliance(hass, OVEN, "Oven")

    await inject(hass, OVEN_STANDBY)
    assert states_of(hass, "cooking", "cooking_state", "cavity_type") == {
        "cooking": STATE_OFF,
        "cooking_state": "standby",
        "cavity_type": "multi_cavity",
    }

    await inject(hass, OVEN_COOKING)
    assert states_of(hass, "cooking", "cooking_state", "cavity_type") == {
        "cooking": STATE_ON,
        "cooking_state": "cooking",
        "cavity_type": "multi_cavity",
    }

    await inject(hass, OVEN_STANDBY)
    assert states_of(hass, "cooking", "cooking_state", "cavity_type") == {
        "cooking": STATE_OFF,
        "cooking_state": "standby",
        "cavity_type": "multi_cavity",
    }


@pytest.mark.parametrize(
    ("type_id", "name"),
    [pytest.param(OVEN, "Oven", id="oven"), pytest.param(RANGE, "Range", id="range")],
)
@pytest.mark.parametrize(
    ("cavity_byte", "expected"),
    [
        (0x01, "single_cavity"),
        (0x02, "multi_cavity"),
        (0x00, STATE_UNKNOWN),
        (0x03, STATE_UNKNOWN),
        (0x0F, STATE_UNKNOWN),
        (0xF0, STATE_UNKNOWN),
        (0xFF, STATE_UNKNOWN),
    ],
)
async def test_oven_cavity_type(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    type_id: int,
    name: str,
    cavity_byte: int,
    expected: str,
) -> None:
    """Ovens and ranges report their cavity type as an enabled diagnostic sensor."""
    entry = await setup_appliance(hass, type_id, name)

    await inject(hass, status_frame(type_id, 1, 0x01, cavity_byte))

    state = get_state(hass, "cavity_type")
    assert state.state == expected
    assert state.attributes[ATTR_DEVICE_CLASS] == SensorDeviceClass.ENUM
    assert state.attributes[ATTR_OPTIONS] == CAVITY_TYPE_OPTIONS
    registry_entry = registry_entries(hass, entry)["cavity_type"]
    assert registry_entry.entity_category is EntityCategory.DIAGNOSTIC
    assert registry_entry.disabled_by is None
    assert registry_entry.entity_id == f"sensor.samsung_{name.lower()}_cavity_type"
    assert functional_keys(hass, entry) == COOKING_KEYS
    assert_no_errors(caplog)


async def test_oven_version_0_has_no_cavity_type(hass: HomeAssistant) -> None:
    """The cavity byte only exists from version 1; the sensor appears with it."""
    entry = await setup_appliance(hass, OVEN, "Oven")

    await inject(hass, status_frame(OVEN, 0, 0x02, 0x01))
    assert entity_keys(hass, entry) == COOKING_KEYS | STATUS_DIAGNOSTIC_KEYS
    assert hass.states.get("sensor.samsung_oven_cavity_type") is None
    assert get_state(hass, "cooking").state == STATE_ON

    await inject(hass, status_frame(OVEN, 1, 0x02, 0x01))
    assert entity_keys(hass, entry) == OVEN_KEYS | STATUS_DIAGNOSTIC_KEYS
    assert hass.states.get("sensor.samsung_oven_cavity_type").state == "single_cavity"


@pytest.mark.parametrize(
    ("smart_control_byte", "expected"),
    [
        (0x0F, STATE_ON),
        (0xF0, STATE_OFF),
        (0x00, STATE_UNKNOWN),
        (0x01, STATE_UNKNOWN),
        (0x02, STATE_UNKNOWN),
        (0xFF, STATE_UNKNOWN),
    ],
)
async def test_cooktop_smart_control(
    hass: HomeAssistant, smart_control_byte: int, expected: str
) -> None:
    """The second cooktop byte is Smart Control, not a cavity type."""
    entry = await setup_appliance(hass, COOKTOP, "Cooktop")

    await inject(hass, status_frame(COOKTOP, 0, 0x02, smart_control_byte))

    assert entity_keys(hass, entry) == COOKTOP_KEYS | STATUS_DIAGNOSTIC_KEYS
    assert functional_keys(hass, entry) == COOKTOP_KEYS
    assert states_of(hass, "cooking", "cooking_state", "smart_control") == {
        "cooking": STATE_ON,
        "cooking_state": "cooking",
        "smart_control": expected,
    }
    assert (
        entity_id_of(hass, "smart_control")
        == "binary_sensor.samsung_cooktop_smart_control"
    )


@pytest.mark.parametrize(
    ("type_id", "name"),
    [
        pytest.param(OVEN, "Oven", id="oven"),
        pytest.param(RANGE, "Range", id="range"),
        pytest.param(MICROWAVE, "Microwave", id="microwave"),
    ],
)
async def test_only_the_cooktop_has_smart_control(
    hass: HomeAssistant, type_id: int, name: str
) -> None:
    """A Smart Control byte value on another cooking appliance creates nothing."""
    entry = await setup_appliance(hass, type_id, name)

    await inject(hass, status_frame(type_id, 1, 0x01, 0x0F))

    assert "smart_control" not in entity_keys(hass, entry)
    assert functional_keys(hass, entry) == COOKING_KEYS


# -- air conditioner, air purifier, dehumidifier -------------------------------


@pytest.mark.parametrize(
    ("type_id", "name"),
    [
        pytest.param(AIR_CONDITIONER, "Air Conditioner", id="air_conditioner"),
        pytest.param(
            SYSTEM_AIR_CONDITIONER,
            "System Air Conditioner",
            id="system_air_conditioner",
        ),
        pytest.param(AIR_PURIFIER, "Air Purifier", id="air_purifier"),
        pytest.param(
            AIR_PURIFIER_HUMIDIFIER,
            "Air Purifier Humidifier",
            id="air_purifier_humidifier",
        ),
        pytest.param(DEHUMIDIFIER, "Dehumidifier", id="dehumidifier"),
    ],
)
@pytest.mark.parametrize(
    ("power_byte", "expected"),
    [
        (0x81, STATE_ON),
        (0x80, STATE_OFF),
        (0x00, STATE_UNKNOWN),
        (0x01, STATE_UNKNOWN),
        (0x05, STATE_UNKNOWN),
        (0x0F, STATE_UNKNOWN),
        (0xF1, STATE_UNKNOWN),
        (0xFF, STATE_UNKNOWN),
    ],
)
async def test_air_appliances(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    type_id: int,
    name: str,
    power_byte: int,
    expected: str,
) -> None:
    """Air appliances have one entity that is not diagnostic: their power state."""
    entry = await setup_appliance(hass, type_id, name)

    await inject(hass, status_frame(type_id, 0, power_byte))

    assert entity_keys(hass, entry) == AIR_KEYS | STATUS_DIAGNOSTIC_KEYS
    assert functional_keys(hass, entry) == {"power"}
    state = get_state(hass, "power")
    assert state.state == expected
    assert state.attributes[ATTR_DEVICE_CLASS] == BinarySensorDeviceClass.POWER
    object_id = f"samsung_{name.lower().replace(' ', '_')}"
    assert entity_id_of(hass, "power") == f"binary_sensor.{object_id}_power"
    assert hass.states.async_entity_ids() == [f"binary_sensor.{object_id}_power"]
    device = get_device(hass, entry)
    assert device.name == f"Samsung {name}"
    assert device.model == name
    assert_no_errors(caplog)


async def test_air_purifier_power_transitions(hass: HomeAssistant) -> None:
    """An air purifier follows its power byte."""
    await setup_appliance(hass, AIR_PURIFIER, "Air Purifier")

    await inject(hass, AIR_PURIFIER_ON)
    assert hass.states.get("binary_sensor.samsung_air_purifier_power").state == STATE_ON

    await inject(hass, AIR_PURIFIER_OFF)
    assert (
        hass.states.get("binary_sensor.samsung_air_purifier_power").state == STATE_OFF
    )

    await inject(hass, status_frame(AIR_PURIFIER, 0))
    assert (
        hass.states.get("binary_sensor.samsung_air_purifier_power").state
        == STATE_UNKNOWN
    )

    await inject(hass, AIR_PURIFIER_ON)
    assert hass.states.get("binary_sensor.samsung_air_purifier_power").state == STATE_ON


# -- robot vacuum --------------------------------------------------------------


@pytest.mark.parametrize(
    ("run_byte", "vacuum_state"),
    [
        (0x81, "cleaning_available"),
        (0x80, "cleaning_active"),
        (0x01, "start_disabled"),
        (0x00, "stop_disabled"),
        (0x02, STATE_UNKNOWN),
        (0x0F, STATE_UNKNOWN),
        (0xFF, STATE_UNKNOWN),
    ],
)
@pytest.mark.parametrize(
    ("charge_byte", "charging_state"),
    [
        (0x80, "return_to_charge_available"),
        (0x00, "charging_or_docked"),
        (0x01, STATE_UNKNOWN),
        (0x81, STATE_UNKNOWN),
        (0xFF, STATE_UNKNOWN),
    ],
)
async def test_robot_vacuum(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    run_byte: int,
    vacuum_state: str,
    charge_byte: int,
    charging_state: str,
) -> None:
    """A robot vacuum reports its cleaning and charging state as enum sensors."""
    entry = await setup_appliance(hass, ROBOT_VACUUM, "Robot Vacuum")

    await inject(hass, status_frame(ROBOT_VACUUM, 0, run_byte, charge_byte))

    assert entity_keys(hass, entry) == ROBOT_VACUUM_KEYS | STATUS_DIAGNOSTIC_KEYS
    assert functional_keys(hass, entry) == ROBOT_VACUUM_KEYS

    state = hass.states.get("sensor.samsung_robot_vacuum_vacuum_state")
    assert state is not None
    assert state.state == vacuum_state
    assert state.attributes[ATTR_DEVICE_CLASS] == SensorDeviceClass.ENUM
    assert state.attributes[ATTR_OPTIONS] == VACUUM_STATE_OPTIONS

    state = hass.states.get("sensor.samsung_robot_vacuum_charging_state")
    assert state is not None
    assert state.state == charging_state
    assert state.attributes[ATTR_DEVICE_CLASS] == SensorDeviceClass.ENUM
    assert state.attributes[ATTR_OPTIONS] == CHARGING_STATE_OPTIONS
    assert_no_errors(caplog)


async def test_robot_vacuum_transitions(hass: HomeAssistant) -> None:
    """A robot vacuum leaves its dock, cleans and comes back."""
    await setup_appliance(hass, ROBOT_VACUUM, "Robot Vacuum")

    await inject(hass, ROBOT_VACUUM_DOCKED)
    assert states_of(hass, "vacuum_state", "charging_state") == {
        "vacuum_state": "cleaning_available",
        "charging_state": "charging_or_docked",
    }

    await inject(hass, ROBOT_VACUUM_CLEANING)
    assert states_of(hass, "vacuum_state", "charging_state") == {
        "vacuum_state": "cleaning_active",
        "charging_state": "return_to_charge_available",
    }

    await inject(hass, ROBOT_VACUUM_DOCKED)
    assert states_of(hass, "vacuum_state", "charging_state") == {
        "vacuum_state": "cleaning_available",
        "charging_state": "charging_or_docked",
    }


# -- appliances that are only identified ---------------------------------------


@pytest.mark.parametrize(
    ("type_id", "name", "type_state"),
    [
        pytest.param(SHOE_CARE, "Shoe Care", "shoe_management_device", id="shoe_care"),
        pytest.param(
            MICROPLASTIC_FILTER,
            "Microplastic Filter",
            "microplastic_filter",
            id="microplastic_filter",
        ),
        pytest.param(AIR_SENSOR, "Air Sensor", "air_sensor", id="air_sensor"),
        pytest.param(HOOD, "Hood", "hood", id="hood"),
        pytest.param(
            WATER_PURIFIER, "Water Purifier", "water_purifier", id="water_purifier"
        ),
    ],
)
@pytest.mark.parametrize(
    "status",
    [
        pytest.param((), id="no_status"),
        pytest.param((0x81,), id="air_power_on"),
        pytest.param((0x01, 0x19, 0x0F, 0x0F, 0x0F, 0x2A, 0x00), id="washer_fields"),
        pytest.param((0x04, 0x01, 0x03, 0x01, 0x4D, 0x22, 0x03, 0x01, 0x0F), id="tlv"),
    ],
)
@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_identified_only_appliances(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    type_id: int,
    name: str,
    type_state: str,
    status: tuple[int, ...],
) -> None:
    """Types without a known status layout only get their diagnostic entities."""
    entry = await setup_identity_only(hass)

    await inject(hass, status_frame(type_id, 0, *status))

    assert entity_keys(hass, entry) == STATUS_DIAGNOSTIC_KEYS
    assert functional_keys(hass, entry) == set()
    object_id = f"samsung_{name.lower().replace(' ', '_')}"
    assert set(hass.states.async_entity_ids()) == {
        f"sensor.{object_id}_appliance_type",
        f"sensor.{object_id}_signal_strength",
    }
    assert get_state(hass, "device_type").state == type_state
    assert get_state(hass, "signal_strength").state == "-60"

    assert entry.title == f"Samsung {name}"
    assert entry.data[CONF_DEVICE_TYPE] == type_id
    device = get_device(hass, entry)
    assert device.name == f"Samsung {name}"
    assert device.model == name
    assert device.manufacturer == "Samsung"
    assert entry.state is ConfigEntryState.LOADED
    assert_no_errors(caplog)


@pytest.mark.parametrize("type_id", [UNKNOWN_TYPE, 0x01, 0x54, 0xFF])
@pytest.mark.parametrize(
    "status",
    [
        pytest.param((), id="no_status"),
        pytest.param((0x01, 0x19, 0x0F, 0x0F, 0x0F, 0x2A, 0x00), id="washer_fields"),
        pytest.param((0x04, 0x01, 0x03, 0x01, 0x4D, 0x22, 0x03, 0x01, 0x0F), id="tlv"),
    ],
)
@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_unknown_device_type(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    type_id: int,
    status: tuple[int, ...],
) -> None:
    """A type id that is not in the table is set up without a type or entities."""
    entry = await setup_identity_only(hass)

    await inject(hass, status_frame(type_id, 0, *status))

    assert entity_keys(hass, entry) == STATUS_DIAGNOSTIC_KEYS
    assert functional_keys(hass, entry) == set()
    state = get_state(hass, "device_type")
    assert state.state == STATE_UNKNOWN
    assert len(state.attributes[ATTR_OPTIONS]) == len(APPLIANCES)
    assert get_state(hass, "signal_strength").state == "-60"

    # Nothing better than the generic name is known.
    assert entry.title == "Samsung Appliance"
    assert entry.data[CONF_DEVICE_TYPE] == type_id
    device = get_device(hass, entry)
    assert device.name == "Samsung Appliance"
    assert device.manufacturer == "Samsung"
    assert entry.state is ConfigEntryState.LOADED
    assert_no_errors(caplog)


# -- wine cellar, kimchi refrigerator, cube refrigerator ----------------------


TLV_TYPES = [
    pytest.param(WINE_CELLAR, "Wine Cellar", "samsung_wine_cellar", id="wine_cellar"),
    pytest.param(
        KIMCHI_REFRIGERATOR,
        "Kimchi Refrigerator",
        "samsung_kimchi_refrigerator",
        id="kimchi_refrigerator",
    ),
    pytest.param(
        CUBE_REFRIGERATOR,
        "Cube Refrigerator",
        "samsung_cube_refrigerator",
        id="cube_refrigerator",
    ),
]


@pytest.mark.parametrize(("type_id", "name", "object_id"), TLV_TYPES)
async def test_tlv_appliances_use_the_refrigerator_schema(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    type_id: int,
    name: str,
    object_id: str,
) -> None:
    """Wine cellars and kimchi / cube refrigerators decode like a refrigerator."""
    hass.config.units = US_CUSTOMARY_SYSTEM
    entry = await setup_appliance(hass, type_id, name)

    await inject(hass, as_type(FRIDGE_IDLE, type_id))

    assert entity_keys(hass, entry) == TLV_KEYS | STATUS_DIAGNOSTIC_KEYS
    assert functional_keys(hass, entry) == TLV_KEYS - {"quick_control_alert"}

    state = hass.states.get(f"sensor.{object_id}_fridge_temperature")
    assert state is not None
    assert state.state == "37"
    assert state.attributes[ATTR_UNIT_OF_MEASUREMENT] == UnitOfTemperature.FAHRENHEIT
    assert state.attributes[ATTR_DEVICE_CLASS] == SensorDeviceClass.TEMPERATURE

    state = hass.states.get(f"sensor.{object_id}_freezer_temperature")
    assert state is not None
    assert state.state == "0"
    assert state.attributes[ATTR_UNIT_OF_MEASUREMENT] == UnitOfTemperature.FAHRENHEIT

    state = hass.states.get(f"binary_sensor.{object_id}_door")
    assert state is not None
    assert state.state == STATE_OFF
    assert state.attributes[ATTR_DEVICE_CLASS] == BinarySensorDeviceClass.DOOR
    assert states_of(hass, "power_cool", "power_freeze") == {
        "power_cool": STATE_OFF,
        "power_freeze": STATE_OFF,
    }

    await inject(hass, as_type(FRIDGE_DOOR_OPEN, type_id))
    assert hass.states.get(f"binary_sensor.{object_id}_door").state == STATE_ON
    assert hass.states.get(f"sensor.{object_id}_fridge_temperature").state == "37"

    # Rapid cooling hides the temperature; the last reading is kept.
    await inject(hass, as_type(FRIDGE_POWER_COOL, type_id))
    assert states_of(hass, "door", "power_cool", "power_freeze") == {
        "door": STATE_OFF,
        "power_cool": STATE_ON,
        "power_freeze": STATE_OFF,
    }
    assert hass.states.get(f"sensor.{object_id}_fridge_temperature").state == "37"

    device = get_device(hass, entry)
    assert device.name == f"Samsung {name}"
    assert device.model == name
    assert device.manufacturer == "Samsung"
    assert_no_errors(caplog)


@pytest.mark.parametrize(("type_id", "name", "object_id"), TLV_TYPES)
async def test_tlv_appliances_in_celsius(
    hass: HomeAssistant, type_id: int, name: str, object_id: str
) -> None:
    """A Celsius panel is reported in Celsius."""
    await setup_appliance(hass, type_id, name)

    await inject(hass, as_type(FRIDGE_CELSIUS, type_id))

    state = hass.states.get(f"sensor.{object_id}_fridge_temperature")
    assert state is not None
    assert float(state.state) == pytest.approx(3)
    assert state.attributes[ATTR_UNIT_OF_MEASUREMENT] == UnitOfTemperature.CELSIUS

    state = hass.states.get(f"sensor.{object_id}_freezer_temperature")
    assert state is not None
    assert float(state.state) == pytest.approx(-18)
    assert state.attributes[ATTR_UNIT_OF_MEASUREMENT] == UnitOfTemperature.CELSIUS


# -- naming of an entry that was discovered from an identity frame -------------


async def test_identity_only_entry_becomes_a_washer(hass: HomeAssistant) -> None:
    """The first status frame names the entry, the device and the entities."""
    entry = await setup_identity_only(hass)
    assert entry.title == "Samsung Appliance"
    assert entry.data == {CONF_DEVICE_TYPE: None, CONF_SERIAL_TAIL: None}
    assert entity_keys(hass, entry) == set()

    await inject(hass, WASHER_RUNNING)

    assert entry.title == "Samsung Washer"
    assert entry.data == {CONF_DEVICE_TYPE: WASHER, CONF_SERIAL_TAIL: None}
    device = get_device(hass, entry)
    assert device.name == "Samsung Washer"
    assert device.name_by_user is None
    assert device.model == "Washer"
    assert device.manufacturer == "Samsung"
    assert hass.states.get("sensor.samsung_washer_operation_status").state == "running"
    assert hass.states.get("sensor.samsung_washer_remaining_time").state == "85"
    assert hass.states.get("binary_sensor.samsung_washer_power").state == STATE_ON

    # Later frames change nothing about the names.
    await inject(hass, WASHER_FINISHED)
    assert entry.title == "Samsung Washer"
    assert get_device(hass, entry).name == "Samsung Washer"


async def test_identity_frame_first_then_status_frame(hass: HomeAssistant) -> None:
    """A device created from the identity frame is renamed with the entry."""
    entry = await setup_identity_only(hass)

    await inject(hass, FRIDGE_420C)

    assert entry.title == "Samsung Appliance"
    assert entry.data == {CONF_DEVICE_TYPE: None, CONF_SERIAL_TAIL: None}
    assert entity_keys(hass, entry) == IDENTITY_KEYS | {"signal_strength"}
    assert functional_keys(hass, entry) == set()
    device = get_device(hass, entry)
    assert device.name == "Samsung Appliance"
    assert device.model is None
    assert device.manufacturer == "Samsung"

    await inject(hass, WASHER_RUNNING)

    assert entry.title == "Samsung Washer"
    assert entry.data == {CONF_DEVICE_TYPE: WASHER, CONF_SERIAL_TAIL: None}
    device = get_device(hass, entry)
    assert device.name == "Samsung Washer"
    assert device.model == "Washer"
    assert device.manufacturer == "Samsung"
    assert entity_keys(hass, entry) == (
        LAUNDRY_EXTENDED_KEYS | STATUS_DIAGNOSTIC_KEYS | IDENTITY_KEYS
    )
    assert functional_keys(hass, entry) == LAUNDRY_EXTENDED_KEYS
    # The entities created from now on are named after the washer.
    assert hass.states.get("sensor.samsung_washer_operation_status").state == "running"
    assert hass.states.get("sensor.samsung_washer_remaining_time").state == "85"
    assert hass.states.get("binary_sensor.samsung_washer_power").state == STATE_ON


async def test_serial_tail_is_kept_in_the_new_title(hass: HomeAssistant) -> None:
    """The serial number tail of the generated title survives the renaming."""
    entry = await setup_entry(
        hass,
        address=ADDRESS,
        title="Samsung Appliance (231A)",
        device_type=None,
        serial_tail="231A",
    )

    await inject(hass, WASHER_RUNNING)

    assert entry.title == "Samsung Washer (231A)"
    assert entry.data == {CONF_DEVICE_TYPE: WASHER, CONF_SERIAL_TAIL: "231A"}
    device = get_device(hass, entry)
    assert device.name == "Samsung Washer (231A)"
    assert device.model == "Washer"
    assert (
        hass.states.get("sensor.samsung_washer_231a_operation_status").state
        == "running"
    )


async def test_serial_tail_learned_with_the_status_frame(hass: HomeAssistant) -> None:
    """A scan response appended to the status frame completes the title."""
    entry = await setup_identity_only(hass)

    await inject(hass, WASHER_RUNNING + SCAN_RSP)

    assert entry.title == "Samsung Washer (231A)"
    assert entry.data == {CONF_DEVICE_TYPE: WASHER, CONF_SERIAL_TAIL: "231A"}
    device = get_device(hass, entry)
    assert device.name == "Samsung Washer (231A)"
    assert device.model == "Washer"
    assert states_of(hass, "operation_status", "progress") == {
        "operation_status": "running",
        "progress": "42",
    }


async def test_serial_tail_then_type_are_both_added_to_the_title(
    hass: HomeAssistant,
) -> None:
    """The generated title is upgraded twice: serial tail first, then the type."""
    entry = await setup_identity_only(hass)

    await inject(hass, FRIDGE_420C + SCAN_RSP)

    assert entry.title == "Samsung Appliance (231A)"
    assert entry.data == {CONF_DEVICE_TYPE: None, CONF_SERIAL_TAIL: "231A"}
    device = get_device(hass, entry)
    assert device.name == "Samsung Appliance (231A)"
    assert device.model is None

    await inject(hass, WASHER_RUNNING)

    assert entry.title == "Samsung Washer (231A)"
    assert entry.data == {CONF_DEVICE_TYPE: WASHER, CONF_SERIAL_TAIL: "231A"}
    device = get_device(hass, entry)
    assert device.name == "Samsung Washer (231A)"
    assert device.model == "Washer"
    assert (
        hass.states.get("sensor.samsung_washer_231a_operation_status").state
        == "running"
    )


async def test_stored_type_describes_the_device_before_a_status_frame(
    hass: HomeAssistant,
) -> None:
    """The type remembered by the entry is the model before any status frame."""
    entry = await setup_appliance(hass, WASHER, "Washer")

    await inject(hass, FRIDGE_420C)

    assert entity_keys(hass, entry) == IDENTITY_KEYS | {"signal_strength"}
    assert hass.states.async_entity_ids() == []
    device = get_device(hass, entry)
    assert device.name == "Samsung Washer"
    assert device.model == "Washer"
    assert device.manufacturer == "Samsung"
    assert entry.title == "Samsung Washer"
    assert entry.data == {CONF_DEVICE_TYPE: WASHER, CONF_SERIAL_TAIL: None}

    await inject(hass, WASHER_RUNNING)
    assert entity_keys(hass, entry) == (
        LAUNDRY_EXTENDED_KEYS | STATUS_DIAGNOSTIC_KEYS | IDENTITY_KEYS
    )
    assert get_device(hass, entry).model == "Washer"


async def test_user_title_is_left_alone(hass: HomeAssistant) -> None:
    """A title the user chose is kept when the appliance type becomes known."""
    entry = await setup_identity_only(hass, title="Laundry room")

    await inject(hass, WASHER_RUNNING)

    assert entry.title == "Laundry room"
    # The type is still remembered and shown as the device model.
    assert entry.data == {CONF_DEVICE_TYPE: WASHER, CONF_SERIAL_TAIL: None}
    device = get_device(hass, entry)
    assert device.name == "Laundry room"
    assert device.model == "Washer"
    assert hass.states.get("sensor.laundry_room_operation_status").state == "running"


async def test_user_title_is_left_alone_after_identity_frame(
    hass: HomeAssistant,
) -> None:
    """A renamed entry keeps its title and device name across both frame kinds."""
    entry = await setup_identity_only(hass, title="Laundry room")
    await inject(hass, FRIDGE_420C)
    assert get_device(hass, entry).name == "Laundry room"

    await inject(hass, WASHER_RUNNING)

    assert entry.title == "Laundry room"
    assert entry.data == {CONF_DEVICE_TYPE: WASHER, CONF_SERIAL_TAIL: None}
    device = get_device(hass, entry)
    assert device.name == "Laundry room"
    assert device.model == "Washer"


async def test_title_renamed_while_running_is_left_alone(hass: HomeAssistant) -> None:
    """A title changed after setup, before the type is known, is not replaced."""
    entry = await setup_identity_only(hass)
    await inject(hass, FRIDGE_420C)
    hass.config_entries.async_update_entry(entry, title="Basement washer")
    await hass.async_block_till_done()

    await inject(hass, WASHER_RUNNING)

    assert entry.title == "Basement washer"
    assert entry.data == {CONF_DEVICE_TYPE: WASHER, CONF_SERIAL_TAIL: None}
    assert get_device(hass, entry).model == "Washer"


async def test_user_device_name_is_left_alone(hass: HomeAssistant) -> None:
    """A device the user renamed keeps that name when the entry is retitled."""
    entry = await setup_identity_only(hass)
    await inject(hass, FRIDGE_420C)
    device_registry = dr.async_get(hass)
    device_registry.async_update_device(
        get_device(hass, entry).id, name_by_user="Utility room washer"
    )

    await inject(hass, WASHER_RUNNING)

    assert entry.title == "Samsung Washer"
    device = get_device(hass, entry)
    assert device.name_by_user == "Utility room washer"
    assert device.name == "Samsung Washer"
    assert device.model == "Washer"

    await inject(hass, WASHER_FINISHED)
    device = get_device(hass, entry)
    assert device.name_by_user == "Utility room washer"
    assert device.name == "Samsung Washer"


async def test_known_type_entry_is_not_retitled(hass: HomeAssistant) -> None:
    """An entry that already knows its type keeps whatever title it has."""
    entry = await setup_entry(
        hass,
        address=ADDRESS,
        title="Garage washer",
        device_type=WASHER,
        serial_tail=None,
    )

    await inject(hass, WASHER_RUNNING)
    await inject(hass, WASHER_FINISHED)

    assert entry.title == "Garage washer"
    assert entry.data == {CONF_DEVICE_TYPE: WASHER, CONF_SERIAL_TAIL: None}
    device = get_device(hass, entry)
    assert device.name == "Garage washer"
    assert device.model == "Washer"
    assert hass.states.get("sensor.garage_washer_cycle_phase").state == "finished"
