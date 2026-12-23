"""Tests for the refrigerator binary sensors of Samsung Appliances BLE."""

from collections.abc import Generator
from datetime import timedelta
import time
from unittest.mock import patch

from habluetooth.const import FALLBACK_MAXIMUM_STALE_ADVERTISEMENT_SECONDS
import pytest

from custom_components.samsung_ble.const import DOMAIN
from homeassistant.components.binary_sensor import (
    DOMAIN as BINARY_SENSOR_DOMAIN,
    BinarySensorDeviceClass,
)
from homeassistant.components.sensor import DOMAIN as SENSOR_DOMAIN
from homeassistant.const import (
    ATTR_DEVICE_CLASS,
    ATTR_FRIENDLY_NAME,
    EVENT_STATE_CHANGED,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    EntityCategory,
)
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.util import dt as dt_util

from . import (
    AIR_PURIFIER_ON,
    FRIDGE_420C,
    FRIDGE_420C_WITH_SCAN_RSP,
    FRIDGE_ADDRESS,
    FRIDGE_DOOR_OPEN,
    FRIDGE_DOOR_OPEN_WITH_SCAN_RSP,
    FRIDGE_IDLE,
    FRIDGE_IDLE_WITH_SCAN_RSP,
    FRIDGE_POWER_COOL,
    FRIDGE_POWER_FREEZE,
    IMPOSSIBLE_LENGTH_STATUS_ARRAYS,
    OVEN_COOKING,
    ROBOT_VACUUM_CLEANING,
    SCAN_RSP,
    UNRECOGNISED_STATUS_ARRAYS,
    WASHER_RUNNING,
)
from .common import inject_payload, patch_bluetooth_time, setup_entry
from .helpers import async_fire_time_changed

KEY_DOOR = "door"
KEY_POWER_COOL = "power_cool"
KEY_POWER_FREEZE = "power_freeze"
KEY_QUICK_CONTROL_ALERT = "quick_control_alert"
KEY_SMARTTHINGS_ONBOARDED = "smartthings_onboarded"
REFRIGERATOR_KEYS = {
    KEY_DOOR,
    KEY_POWER_COOL,
    KEY_POWER_FREEZE,
    KEY_QUICK_CONTROL_ALERT,
}

OTHER_ADDRESS = "AA:BB:CC:DD:EE:01"

# Refrigerator TLV records (tag, length, value), as broadcast by the
# RF25C5551SR/AA.
TLV_TAG_DOOR = 0x03
TLV_TAG_QUICK_CONTROL = 0x04
RECORD_FRIDGE_37F = bytes.fromhex("0103014d22")
RECORD_FREEZER_0F = bytes.fromhex("0103002822")
RECORD_POWER_COOL = bytes.fromhex("0201d1")
RECORD_POWER_FREEZE = bytes.fromhex("0201d0")
RECORD_DOOR_CLOSED = bytes.fromhex("0301f0")
RECORD_DOOR_OPEN = bytes.fromhex("03010f")
RECORD_QUICK_CONTROL_HIDE = bytes.fromhex("0401f0")
RECORD_QUICK_CONTROL_SHOW = bytes.fromhex("04010f")

# Offset of the "owned" flag inside a 0x420C identity frame.
IDENTITY_OWNED_INDEX = 14

# A recognised appliance type whose status layout is not known (range hood).
HOOD_STATUS = bytes.fromhex("421f7800") + b"\xff" * 20


def refrigerator_frame(*records: bytes, device_type: int = 0x00) -> bytes:
    """Build a 24-byte 0x421F refrigerator frame from TLV records."""
    frame = bytes([0x42, 0x1F, device_type, 0x00, len(records)]) + b"".join(records)
    assert len(frame) <= 24
    return frame.ljust(24, b"\xff")


def tlv_value_index(frame: bytes, tag: int) -> int:
    """Return the offset of the value byte of a TLV record, by walking the TLVs."""
    position = 5  # 2-byte prefix, device type, version, record count
    for _ in range(frame[4]):
        record_tag, length = frame[position], frame[position + 1]
        if record_tag == tag:
            assert length == 1
            return position + 2
        position += 2 + length
    raise AssertionError(f"no TLV record with tag 0x{tag:02X}")


def with_byte(frame: bytes, index: int, value: int) -> bytes:
    """Return a copy of a frame with one byte replaced."""
    patched = bytearray(frame)
    patched[index] = value
    return bytes(patched)


DOOR_INDEX = tlv_value_index(FRIDGE_IDLE, TLV_TAG_DOOR)
QUICK_CONTROL_INDEX = tlv_value_index(FRIDGE_IDLE, TLV_TAG_QUICK_CONTROL)

FRIDGE_BOTH_POWER_MODES = refrigerator_frame(
    RECORD_POWER_COOL,
    RECORD_POWER_FREEZE,
    RECORD_DOOR_CLOSED,
    RECORD_QUICK_CONTROL_HIDE,
)
FRIDGE_ONLY = refrigerator_frame(
    RECORD_FRIDGE_37F, RECORD_DOOR_CLOSED, RECORD_QUICK_CONTROL_HIDE
)
FREEZER_ONLY = refrigerator_frame(
    RECORD_FREEZER_0F, RECORD_DOOR_CLOSED, RECORD_QUICK_CONTROL_HIDE
)
TEMPERATURES_ONLY = refrigerator_frame(RECORD_FRIDGE_37F, RECORD_FREEZER_0F)


@pytest.fixture
def entity_registry_enabled_by_default() -> Generator[None]:
    """Enable every entity when it is first added to the registry.

    Same as the Home Assistant core fixture of this name, which is not shipped
    with pytest-homeassistant-custom-component.
    """
    with patch(
        "homeassistant.helpers.entity.Entity.entity_registry_enabled_default",
        return_value=True,
    ):
        yield


def entity_id_for(
    hass: HomeAssistant, key: str, address: str = FRIDGE_ADDRESS
) -> str | None:
    """Return the entity id of a binary sensor, looked up by its unique id."""
    return er.async_get(hass).async_get_entity_id(
        BINARY_SENSOR_DOMAIN, DOMAIN, f"{address}-{key}"
    )


def state_of(hass: HomeAssistant, key: str, address: str = FRIDGE_ADDRESS) -> str:
    """Return the state of a binary sensor that must exist."""
    entity_id = entity_id_for(hass, key, address)
    assert entity_id is not None, f"binary sensor {key} is not registered"
    state = hass.states.get(entity_id)
    assert state is not None, f"binary sensor {key} has no state"
    return state.state


def registered_keys(hass: HomeAssistant, domain: str, address: str) -> set[str]:
    """Return the keys of the entities registered for an appliance."""
    prefix = f"{address}-"
    registry = er.async_get(hass)
    return {
        entity.unique_id.removeprefix(prefix)
        for entry in hass.config_entries.async_entries(DOMAIN)
        for entity in er.async_entries_for_config_entry(registry, entry.entry_id)
        if entity.domain == domain and entity.unique_id.startswith(prefix)
    }


def test_frame_helpers_match_the_captured_frames() -> None:
    """The TLV helpers agree with the frames captured from the refrigerator."""
    assert (
        refrigerator_frame(
            RECORD_FRIDGE_37F,
            RECORD_FREEZER_0F,
            RECORD_DOOR_CLOSED,
            RECORD_QUICK_CONTROL_HIDE,
        )
        == FRIDGE_IDLE
    )
    assert (
        refrigerator_frame(
            RECORD_FRIDGE_37F,
            RECORD_FREEZER_0F,
            RECORD_DOOR_OPEN,
            RECORD_QUICK_CONTROL_HIDE,
        )
        == FRIDGE_DOOR_OPEN
    )
    assert FRIDGE_IDLE[DOOR_INDEX] == 0xF0
    assert FRIDGE_DOOR_OPEN[DOOR_INDEX] == 0x0F
    assert with_byte(FRIDGE_IDLE, DOOR_INDEX, 0x0F) == FRIDGE_DOOR_OPEN
    assert FRIDGE_IDLE[QUICK_CONTROL_INDEX] == 0xF0
    assert DOOR_INDEX != QUICK_CONTROL_INDEX
    assert FRIDGE_420C[IDENTITY_OWNED_INDEX] == 0x01


async def test_no_binary_sensors_before_first_advertisement(
    hass: HomeAssistant,
) -> None:
    """Nothing is created until the appliance has been heard."""
    await setup_entry(hass)

    assert hass.states.async_entity_ids(BINARY_SENSOR_DOMAIN) == []
    assert registered_keys(hass, BINARY_SENSOR_DOMAIN, FRIDGE_ADDRESS) == set()


async def test_door(hass: HomeAssistant) -> None:
    """The door sensor is closed when idle, opens and closes again."""
    await setup_entry(hass)

    await inject_payload(hass, FRIDGE_IDLE)
    entity_id = entity_id_for(hass, KEY_DOOR)
    assert entity_id == "binary_sensor.samsung_refrigerator_231a_door"
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == STATE_OFF
    assert state.attributes[ATTR_DEVICE_CLASS] == BinarySensorDeviceClass.DOOR
    assert state.attributes[ATTR_FRIENDLY_NAME] == "Samsung Refrigerator (231A) Door"

    await inject_payload(hass, FRIDGE_DOOR_OPEN)
    assert state_of(hass, KEY_DOOR) == STATE_ON

    await inject_payload(hass, FRIDGE_IDLE)
    assert state_of(hass, KEY_DOOR) == STATE_OFF


async def test_door_entity_registration(hass: HomeAssistant) -> None:
    """The door sensor is a primary entity attached to the appliance device."""
    entry = await setup_entry(hass)
    await inject_payload(hass, FRIDGE_IDLE)

    entity_id = entity_id_for(hass, KEY_DOOR)
    assert entity_id is not None
    entity = er.async_get(hass).async_get(entity_id)
    assert entity is not None
    assert entity.unique_id == f"{FRIDGE_ADDRESS}-{KEY_DOOR}"
    assert entity.config_entry_id == entry.entry_id
    assert entity.entity_category is None
    assert entity.disabled_by is None
    assert entity.original_device_class == BinarySensorDeviceClass.DOOR

    devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert len(devices) == 1
    assert entity.device_id == devices[0].id


@pytest.mark.parametrize(
    ("closed", "opened"),
    [
        (FRIDGE_IDLE, FRIDGE_DOOR_OPEN),
        (FRIDGE_IDLE_WITH_SCAN_RSP, FRIDGE_DOOR_OPEN_WITH_SCAN_RSP),
        (FRIDGE_IDLE, FRIDGE_DOOR_OPEN_WITH_SCAN_RSP),
        (FRIDGE_IDLE_WITH_SCAN_RSP, FRIDGE_DOOR_OPEN),
    ],
    ids=["24-byte", "32-byte", "24-byte-then-32-byte", "32-byte-then-24-byte"],
)
async def test_door_with_concatenated_scan_response(
    hass: HomeAssistant, closed: bytes, opened: bytes
) -> None:
    """A status frame with the scan response appended decodes the same door."""
    await setup_entry(hass)

    await inject_payload(hass, closed)
    assert state_of(hass, KEY_DOOR) == STATE_OFF

    await inject_payload(hass, opened)
    assert state_of(hass, KEY_DOOR) == STATE_ON

    await inject_payload(hass, closed)
    assert state_of(hass, KEY_DOOR) == STATE_OFF


@pytest.mark.parametrize(
    ("door_byte", "previous", "before", "expected"),
    [
        (0x0F, FRIDGE_IDLE, STATE_OFF, STATE_ON),
        (0xF0, FRIDGE_DOOR_OPEN, STATE_ON, STATE_OFF),
        (0x05, FRIDGE_DOOR_OPEN, STATE_ON, STATE_OFF),
        (0x00, FRIDGE_IDLE, STATE_OFF, STATE_OFF),
        (0x50, FRIDGE_IDLE, STATE_OFF, STATE_OFF),
        (0xFF, FRIDGE_IDLE, STATE_OFF, STATE_OFF),
        (0xAA, FRIDGE_DOOR_OPEN, STATE_ON, STATE_ON),
        (0x0E, FRIDGE_DOOR_OPEN, STATE_ON, STATE_ON),
    ],
    ids=["0x0F", "0xF0", "0x05", "0x00", "0x50", "0xFF", "0xAA", "0x0E"],
)
async def test_door_byte_values(
    hass: HomeAssistant, door_byte: int, previous: bytes, before: str, expected: str
) -> None:
    """0x0F is open, 0xF0 and 0x05 are closed and anything else changes nothing."""
    await setup_entry(hass)
    await inject_payload(hass, previous)
    assert state_of(hass, KEY_DOOR) == before

    await inject_payload(hass, with_byte(FRIDGE_IDLE, DOOR_INDEX, door_byte))

    assert state_of(hass, KEY_DOOR) == expected


async def test_door_recovers_from_unknown_door_byte(hass: HomeAssistant) -> None:
    """An undocumented door byte keeps the door where the last documented one put it."""
    await setup_entry(hass)
    await inject_payload(hass, FRIDGE_DOOR_OPEN)
    assert state_of(hass, KEY_DOOR) == STATE_ON

    await inject_payload(hass, with_byte(FRIDGE_IDLE, DOOR_INDEX, 0x00))
    assert state_of(hass, KEY_DOOR) == STATE_ON

    await inject_payload(hass, FRIDGE_DOOR_OPEN)
    assert state_of(hass, KEY_DOOR) == STATE_ON

    await inject_payload(hass, with_byte(FRIDGE_IDLE, DOOR_INDEX, 0x00))
    await inject_payload(hass, FRIDGE_IDLE)
    assert state_of(hass, KEY_DOOR) == STATE_OFF


@pytest.mark.parametrize(
    ("known", "expected"),
    [(FRIDGE_IDLE, STATE_OFF), (FRIDGE_DOOR_OPEN, STATE_ON)],
    ids=["closed", "open"],
)
@pytest.mark.parametrize(
    "frame",
    [
        pytest.param(with_byte(FRIDGE_IDLE, DOOR_INDEX, 0x00), id="door-byte-0x00"),
        pytest.param(with_byte(FRIDGE_IDLE, DOOR_INDEX, 0x1F), id="door-byte-0x1F"),
        pytest.param(
            refrigerator_frame(
                RECORD_FRIDGE_37F, RECORD_FREEZER_0F, RECORD_QUICK_CONTROL_HIDE
            ),
            id="no-door-record",
        ),
    ],
)
async def test_door_state_unchanged_by_frame_without_door_value(
    hass: HomeAssistant, known: bytes, expected: str, frame: bytes
) -> None:
    """A complete frame that does not say where the door is fires no door change."""
    await setup_entry(hass)
    await inject_payload(hass, known)
    entity_id = entity_id_for(hass, KEY_DOOR)
    assert entity_id is not None
    assert state_of(hass, KEY_DOOR) == expected
    changes: list[Event[EventStateChangedData]] = []

    @callback
    def record_change(event: Event[EventStateChangedData]) -> None:
        if event.data["entity_id"] == entity_id:
            changes.append(event)

    hass.bus.async_listen(EVENT_STATE_CHANGED, record_change)

    await inject_payload(hass, frame)
    await inject_payload(hass, known)

    assert state_of(hass, KEY_DOOR) == expected
    assert changes == []


async def test_door_not_created_for_undecodable_door_record(
    hass: HomeAssistant,
) -> None:
    """A door record that never decoded does not create a door sensor yet."""
    await setup_entry(hass)

    await inject_payload(hass, with_byte(FRIDGE_IDLE, DOOR_INDEX, 0x00))
    assert entity_id_for(hass, KEY_DOOR) is None
    # The rest of the frame was still decoded.
    assert state_of(hass, KEY_POWER_COOL) == STATE_OFF

    await inject_payload(hass, FRIDGE_DOOR_OPEN)
    assert state_of(hass, KEY_DOOR) == STATE_ON


async def test_door_survives_identity_and_scan_response_frames(
    hass: HomeAssistant,
) -> None:
    """Frames without a door record leave the door state alone."""
    await setup_entry(hass)
    await inject_payload(hass, FRIDGE_DOOR_OPEN)
    entity_id = entity_id_for(hass, KEY_DOOR)
    assert entity_id is not None
    changes: list[Event[EventStateChangedData]] = []

    @callback
    def record_change(event: Event[EventStateChangedData]) -> None:
        if event.data["entity_id"] == entity_id:
            changes.append(event)

    hass.bus.async_listen(EVENT_STATE_CHANGED, record_change)

    for payload in (
        FRIDGE_420C,
        FRIDGE_420C_WITH_SCAN_RSP,
        SCAN_RSP,
        FRIDGE_420C,
        FRIDGE_DOOR_OPEN,
        SCAN_RSP,
        FRIDGE_DOOR_OPEN_WITH_SCAN_RSP,
    ):
        await inject_payload(hass, payload)
        assert state_of(hass, KEY_DOOR) == STATE_ON

    assert changes == []


@pytest.mark.parametrize(
    "malformed",
    [
        pytest.param(FRIDGE_DOOR_OPEN[:4], id="no-count-byte"),
        pytest.param(FRIDGE_DOOR_OPEN[:6], id="cut-in-first-record"),
        pytest.param(FRIDGE_DOOR_OPEN[:17], id="cut-in-door-record"),
        pytest.param(
            # Four records announced, the last one runs past the end.
            bytes.fromhex("421f0000040103014d2201030028220301f00405"),
            id="length-overrun",
        ),
        pytest.param(bytes.fromhex("421f"), id="prefix-only"),
        pytest.param(bytes.fromhex("4204010100000000"), id="tv-frame"),
        pytest.param(b"", id="empty"),
        pytest.param(
            FRIDGE_DOOR_OPEN[:5],
            id="cut-after-count-byte",
        ),
        pytest.param(
            FRIDGE_DOOR_OPEN[:10],
            id="cut-after-first-record",
        ),
        pytest.param(
            FRIDGE_DOOR_OPEN[:15],
            id="cut-after-second-record",
        ),
        *UNRECOGNISED_STATUS_ARRAYS,
        *IMPOSSIBLE_LENGTH_STATUS_ARRAYS,
    ],
)
async def test_door_survives_malformed_frames(
    hass: HomeAssistant, malformed: bytes
) -> None:
    """A truncated or foreign frame does not blank or close an open door."""
    await setup_entry(hass)
    await inject_payload(hass, FRIDGE_DOOR_OPEN)
    assert state_of(hass, KEY_DOOR) == STATE_ON

    await inject_payload(hass, malformed)
    assert state_of(hass, KEY_DOOR) == STATE_ON

    await inject_payload(hass, FRIDGE_IDLE)
    assert state_of(hass, KEY_DOOR) == STATE_OFF


@pytest.mark.parametrize(
    "incomplete",
    [
        pytest.param(FRIDGE_IDLE[:10], id="cut-after-fridge-temperature"),
        pytest.param(FRIDGE_POWER_COOL[:13], id="cut-after-power-cool-and-freezer"),
        pytest.param(FRIDGE_DOOR_OPEN[:18], id="cut-after-door-record"),
        *IMPOSSIBLE_LENGTH_STATUS_ARRAYS,
    ],
)
async def test_incomplete_first_frame_creates_no_binary_sensor(
    hass: HomeAssistant, incomplete: bytes
) -> None:
    """Half a frame does not report a door, or a mode as off, when it comes first."""
    await setup_entry(hass)

    await inject_payload(hass, incomplete)

    assert registered_keys(hass, BINARY_SENSOR_DOMAIN, FRIDGE_ADDRESS) == set()
    assert hass.states.async_entity_ids(BINARY_SENSOR_DOMAIN) == []

    # The sensors are created from the first frame that is complete.
    await inject_payload(hass, FRIDGE_BOTH_POWER_MODES)

    assert state_of(hass, KEY_DOOR) == STATE_OFF
    assert state_of(hass, KEY_POWER_COOL) == STATE_ON
    assert state_of(hass, KEY_POWER_FREEZE) == STATE_ON


@pytest.mark.parametrize(
    ("device_type", "title"),
    [
        (0x00, "Samsung Refrigerator"),
        (0x09, "Samsung Cube Refrigerator"),
        (0x10, "Samsung Kimchi Refrigerator"),
        (0x81, "Samsung Wine Cellar"),
    ],
    ids=["refrigerator", "cube-refrigerator", "kimchi-refrigerator", "wine-cellar"],
)
async def test_door_for_every_refrigerator_type(
    hass: HomeAssistant, device_type: int, title: str
) -> None:
    """Every appliance type of the refrigerator family reports its door."""
    await setup_entry(hass, title=title, device_type=device_type, serial_tail=None)

    await inject_payload(
        hass,
        refrigerator_frame(
            RECORD_FRIDGE_37F, RECORD_DOOR_OPEN, device_type=device_type
        ),
    )
    assert state_of(hass, KEY_DOOR) == STATE_ON

    await inject_payload(
        hass,
        refrigerator_frame(
            RECORD_FRIDGE_37F, RECORD_DOOR_CLOSED, device_type=device_type
        ),
    )
    assert state_of(hass, KEY_DOOR) == STATE_OFF


async def test_door_unavailable_when_appliance_stops_advertising(
    hass: HomeAssistant,
) -> None:
    """An open door does not stay open forever once the appliance is gone."""
    await setup_entry(hass)
    start = time.monotonic()
    await inject_payload(hass, FRIDGE_DOOR_OPEN, monotonic_time=start)
    assert state_of(hass, KEY_DOOR) == STATE_ON

    elapsed = FALLBACK_MAXIMUM_STALE_ADVERTISEMENT_SECONDS + 1
    with patch_bluetooth_time(start + elapsed):
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=elapsed))
        await hass.async_block_till_done()
    assert state_of(hass, KEY_DOOR) == STATE_UNAVAILABLE
    assert state_of(hass, KEY_POWER_COOL) == STATE_UNAVAILABLE

    await inject_payload(hass, FRIDGE_IDLE, monotonic_time=start + elapsed + 1)
    assert state_of(hass, KEY_DOOR) == STATE_OFF
    assert state_of(hass, KEY_POWER_COOL) == STATE_OFF


@pytest.mark.parametrize(
    ("key", "expected_entity_id", "name"),
    [
        (
            KEY_POWER_COOL,
            "binary_sensor.samsung_refrigerator_231a_power_cool",
            "Power Cool",
        ),
        (
            KEY_POWER_FREEZE,
            "binary_sensor.samsung_refrigerator_231a_power_freeze",
            "Power Freeze",
        ),
    ],
    ids=["power-cool", "power-freeze"],
)
async def test_power_mode_entity(
    hass: HomeAssistant, key: str, expected_entity_id: str, name: str
) -> None:
    """The rapid cooling sensors are primary running sensors, off when idle."""
    await setup_entry(hass)

    await inject_payload(hass, FRIDGE_IDLE)

    entity_id = entity_id_for(hass, key)
    assert entity_id == expected_entity_id
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == STATE_OFF
    assert state.attributes[ATTR_DEVICE_CLASS] == BinarySensorDeviceClass.RUNNING
    assert state.attributes[ATTR_FRIENDLY_NAME] == f"Samsung Refrigerator (231A) {name}"
    entity = er.async_get(hass).async_get(entity_id)
    assert entity is not None
    assert entity.entity_category is None
    assert entity.disabled_by is None


async def test_power_cool_and_power_freeze(hass: HomeAssistant) -> None:
    """Power Cool and Power Freeze follow their mode icons independently."""
    await setup_entry(hass)

    await inject_payload(hass, FRIDGE_IDLE)
    assert state_of(hass, KEY_POWER_COOL) == STATE_OFF
    assert state_of(hass, KEY_POWER_FREEZE) == STATE_OFF

    await inject_payload(hass, FRIDGE_POWER_COOL)
    assert state_of(hass, KEY_POWER_COOL) == STATE_ON
    assert state_of(hass, KEY_POWER_FREEZE) == STATE_OFF

    await inject_payload(hass, FRIDGE_IDLE)
    assert state_of(hass, KEY_POWER_COOL) == STATE_OFF
    assert state_of(hass, KEY_POWER_FREEZE) == STATE_OFF

    await inject_payload(hass, FRIDGE_POWER_FREEZE)
    assert state_of(hass, KEY_POWER_COOL) == STATE_OFF
    assert state_of(hass, KEY_POWER_FREEZE) == STATE_ON

    await inject_payload(hass, FRIDGE_IDLE)
    assert state_of(hass, KEY_POWER_COOL) == STATE_OFF
    assert state_of(hass, KEY_POWER_FREEZE) == STATE_OFF
    assert state_of(hass, KEY_DOOR) == STATE_OFF


async def test_power_modes_switch_directly_and_run_together(
    hass: HomeAssistant,
) -> None:
    """One mode can replace the other, and both can run at the same time."""
    await setup_entry(hass)
    await inject_payload(hass, FRIDGE_POWER_COOL)
    assert state_of(hass, KEY_POWER_COOL) == STATE_ON
    assert state_of(hass, KEY_POWER_FREEZE) == STATE_OFF

    await inject_payload(hass, FRIDGE_POWER_FREEZE)
    assert state_of(hass, KEY_POWER_COOL) == STATE_OFF
    assert state_of(hass, KEY_POWER_FREEZE) == STATE_ON

    await inject_payload(hass, FRIDGE_BOTH_POWER_MODES)
    assert state_of(hass, KEY_POWER_COOL) == STATE_ON
    assert state_of(hass, KEY_POWER_FREEZE) == STATE_ON

    await inject_payload(hass, FRIDGE_POWER_COOL)
    assert state_of(hass, KEY_POWER_COOL) == STATE_ON
    assert state_of(hass, KEY_POWER_FREEZE) == STATE_OFF

    await inject_payload(hass, FRIDGE_IDLE)
    assert state_of(hass, KEY_POWER_COOL) == STATE_OFF
    assert state_of(hass, KEY_POWER_FREEZE) == STATE_OFF


@pytest.mark.parametrize(
    ("first_frame", "power_cool", "power_freeze"),
    [
        (FRIDGE_POWER_COOL, STATE_ON, STATE_OFF),
        (FRIDGE_POWER_FREEZE, STATE_OFF, STATE_ON),
        (FRIDGE_BOTH_POWER_MODES, STATE_ON, STATE_ON),
    ],
    ids=["power-cool", "power-freeze", "both"],
)
async def test_power_mode_running_in_first_frame(
    hass: HomeAssistant, first_frame: bytes, power_cool: str, power_freeze: str
) -> None:
    """A mode that already runs when Home Assistant starts listening is reported."""
    await setup_entry(hass)

    await inject_payload(hass, first_frame)

    assert state_of(hass, KEY_POWER_COOL) == power_cool
    assert state_of(hass, KEY_POWER_FREEZE) == power_freeze
    assert state_of(hass, KEY_DOOR) == STATE_OFF


@pytest.mark.parametrize(
    ("frame", "expected_keys"),
    [
        (FRIDGE_IDLE, {KEY_DOOR, KEY_POWER_COOL, KEY_POWER_FREEZE}),
        (FRIDGE_ONLY, {KEY_DOOR, KEY_POWER_COOL}),
        (FREEZER_ONLY, {KEY_DOOR, KEY_POWER_FREEZE}),
        (TEMPERATURES_ONLY, {KEY_POWER_COOL, KEY_POWER_FREEZE}),
        (refrigerator_frame(RECORD_DOOR_CLOSED), {KEY_DOOR}),
    ],
    ids=["fridge-freezer", "fridge-only", "freezer-only", "no-door-record", "door"],
)
async def test_binary_sensors_follow_broadcast_records(
    hass: HomeAssistant, frame: bytes, expected_keys: set[str]
) -> None:
    """Sensors exist only for the compartments and records that are broadcast."""
    await setup_entry(hass)

    await inject_payload(hass, frame)

    states = {
        hass.states.get(entity_id).state
        for entity_id in hass.states.async_entity_ids(BINARY_SENSOR_DOMAIN)
    }
    assert states == {STATE_OFF}
    enabled_keys = {
        key
        for key in registered_keys(hass, BINARY_SENSOR_DOMAIN, FRIDGE_ADDRESS)
        if hass.states.get(entity_id_for(hass, key)) is not None
    }
    assert enabled_keys == expected_keys


async def test_compartment_sensor_added_when_compartment_appears(
    hass: HomeAssistant,
) -> None:
    """A compartment that shows up later gets its sensor, the others are kept."""
    await setup_entry(hass)
    await inject_payload(hass, FRIDGE_ONLY)
    assert state_of(hass, KEY_POWER_COOL) == STATE_OFF
    assert entity_id_for(hass, KEY_POWER_FREEZE) is None

    await inject_payload(hass, FRIDGE_POWER_FREEZE)
    assert state_of(hass, KEY_POWER_COOL) == STATE_OFF
    assert state_of(hass, KEY_POWER_FREEZE) == STATE_ON


@pytest.mark.parametrize(
    ("key", "expected_entity_id"),
    [
        (
            KEY_QUICK_CONTROL_ALERT,
            "binary_sensor.samsung_refrigerator_231a_quick_control_popup",
        ),
        (
            KEY_SMARTTHINGS_ONBOARDED,
            "binary_sensor.samsung_refrigerator_231a_smartthings_onboarded",
        ),
    ],
    ids=["quick-control-alert", "smartthings-onboarded"],
)
async def test_diagnostic_binary_sensors_disabled_by_default(
    hass: HomeAssistant, key: str, expected_entity_id: str
) -> None:
    """The popup and onboarding flags are registered but disabled."""
    await setup_entry(hass)
    await inject_payload(hass, FRIDGE_420C)
    await inject_payload(hass, FRIDGE_IDLE)

    entity_id = entity_id_for(hass, key)
    assert entity_id == expected_entity_id
    entity = er.async_get(hass).async_get(entity_id)
    assert entity is not None
    assert entity.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert entity.entity_category is EntityCategory.DIAGNOSTIC
    assert hass.states.get(entity_id) is None
    assert sorted(hass.states.async_entity_ids(BINARY_SENSOR_DOMAIN)) == [
        "binary_sensor.samsung_refrigerator_231a_door",
        "binary_sensor.samsung_refrigerator_231a_power_cool",
        "binary_sensor.samsung_refrigerator_231a_power_freeze",
    ]


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
@pytest.mark.parametrize(
    ("alert_byte", "expected"),
    [
        (0xF0, STATE_OFF),
        (0x0F, STATE_ON),
        (0x05, STATE_ON),
        (0x00, STATE_UNKNOWN),
        (0xAA, STATE_UNKNOWN),
        (0xFF, STATE_UNKNOWN),
    ],
    ids=lambda value: f"0x{value:02X}" if isinstance(value, int) else None,
)
async def test_quick_control_alert(
    hass: HomeAssistant, alert_byte: int, expected: str
) -> None:
    """0x0F and 0x05 show the popup card, 0xF0 hides it, the rest is unknown."""
    await setup_entry(hass)
    # Start from the opposite documented state so every case is a change.
    start_byte = 0x0F if expected == STATE_OFF else 0xF0
    await inject_payload(hass, with_byte(FRIDGE_IDLE, QUICK_CONTROL_INDEX, start_byte))
    entity_id = entity_id_for(hass, KEY_QUICK_CONTROL_ALERT)
    assert entity_id == "binary_sensor.samsung_refrigerator_231a_quick_control_popup"
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == (STATE_ON if expected == STATE_OFF else STATE_OFF)
    assert ATTR_DEVICE_CLASS not in state.attributes
    assert (
        state.attributes[ATTR_FRIENDLY_NAME]
        == "Samsung Refrigerator (231A) Quick Control popup"
    )

    await inject_payload(hass, with_byte(FRIDGE_IDLE, QUICK_CONTROL_INDEX, alert_byte))

    assert state_of(hass, KEY_QUICK_CONTROL_ALERT) == expected
    # The door record next to it is not affected.
    assert state_of(hass, KEY_DOOR) == STATE_OFF


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
@pytest.mark.parametrize("unrecognised", UNRECOGNISED_STATUS_ARRAYS)
async def test_status_array_without_recognised_record_changes_nothing(
    hass: HomeAssistant, unrecognised: bytes
) -> None:
    """A status array of unknown or empty records leaves every sensor alone."""
    await setup_entry(hass)
    await inject_payload(
        hass,
        refrigerator_frame(
            RECORD_POWER_COOL,
            RECORD_FREEZER_0F,
            RECORD_DOOR_OPEN,
            RECORD_QUICK_CONTROL_SHOW,
        ),
    )
    expected = {
        KEY_DOOR: STATE_ON,
        KEY_POWER_COOL: STATE_ON,
        KEY_POWER_FREEZE: STATE_OFF,
        KEY_QUICK_CONTROL_ALERT: STATE_ON,
    }
    assert {key: state_of(hass, key) for key in expected} == expected

    await inject_payload(hass, unrecognised)

    assert {key: state_of(hass, key) for key in expected} == expected


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_quick_control_alert_needs_its_record(hass: HomeAssistant) -> None:
    """Without a quick control record there is no popup sensor."""
    await setup_entry(hass)

    await inject_payload(hass, refrigerator_frame(RECORD_FRIDGE_37F, RECORD_DOOR_OPEN))

    assert entity_id_for(hass, KEY_QUICK_CONTROL_ALERT) is None
    assert state_of(hass, KEY_DOOR) == STATE_ON


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
@pytest.mark.parametrize(
    ("owned_byte", "expected"),
    [
        (0x01, STATE_ON),
        (0x00, STATE_OFF),
        (0x02, STATE_UNKNOWN),
        (0x0F, STATE_UNKNOWN),
        (0xFF, STATE_UNKNOWN),
    ],
    ids=lambda value: f"0x{value:02X}" if isinstance(value, int) else None,
)
async def test_smartthings_onboarded(
    hass: HomeAssistant, owned_byte: int, expected: str
) -> None:
    """The owned flag of the identity frame is on, off or unknown."""
    await setup_entry(hass)

    await inject_payload(hass, with_byte(FRIDGE_420C, IDENTITY_OWNED_INDEX, owned_byte))

    entity_id = entity_id_for(hass, KEY_SMARTTHINGS_ONBOARDED)
    assert entity_id == "binary_sensor.samsung_refrigerator_231a_smartthings_onboarded"
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == expected
    assert ATTR_DEVICE_CLASS not in state.attributes
    assert (
        state.attributes[ATTR_FRIENDLY_NAME]
        == "Samsung Refrigerator (231A) SmartThings onboarded"
    )
    # An identity frame says nothing about the refrigerator itself.
    assert registered_keys(hass, BINARY_SENSOR_DOMAIN, FRIDGE_ADDRESS) == {
        KEY_SMARTTHINGS_ONBOARDED
    }


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_smartthings_onboarded_follows_identity_frames(
    hass: HomeAssistant,
) -> None:
    """The onboarding flag changes with the identity frame only."""
    await setup_entry(hass)

    await inject_payload(hass, FRIDGE_IDLE)
    assert entity_id_for(hass, KEY_SMARTTHINGS_ONBOARDED) is None

    await inject_payload(hass, FRIDGE_420C_WITH_SCAN_RSP)
    assert state_of(hass, KEY_SMARTTHINGS_ONBOARDED) == STATE_ON

    await inject_payload(hass, with_byte(FRIDGE_420C, IDENTITY_OWNED_INDEX, 0x00))
    assert state_of(hass, KEY_SMARTTHINGS_ONBOARDED) == STATE_OFF

    await inject_payload(hass, FRIDGE_DOOR_OPEN)
    assert state_of(hass, KEY_SMARTTHINGS_ONBOARDED) == STATE_OFF
    assert state_of(hass, KEY_DOOR) == STATE_ON

    await inject_payload(hass, with_byte(FRIDGE_420C, IDENTITY_OWNED_INDEX, 0x7F))
    assert state_of(hass, KEY_SMARTTHINGS_ONBOARDED) == STATE_UNKNOWN

    await inject_payload(hass, FRIDGE_420C)
    assert state_of(hass, KEY_SMARTTHINGS_ONBOARDED) == STATE_ON
    assert state_of(hass, KEY_DOOR) == STATE_ON


@pytest.mark.parametrize(
    ("frame", "device_type", "title", "expected_keys"),
    [
        (WASHER_RUNNING, 0x20, "Samsung Washer", {"smart_control", "power"}),
        (OVEN_COOKING, 0x51, "Samsung Oven", {"cooking"}),
        (AIR_PURIFIER_ON, 0x70, "Samsung Air Purifier", {"power"}),
        (ROBOT_VACUUM_CLEANING, 0x80, "Samsung Robot Vacuum", set()),
        (HOOD_STATUS, 0x78, "Samsung Hood", set()),
    ],
    ids=["washer", "oven", "air-purifier", "robot-vacuum", "hood"],
)
async def test_no_refrigerator_binary_sensors_for_other_appliances(
    hass: HomeAssistant,
    frame: bytes,
    device_type: int,
    title: str,
    expected_keys: set[str],
) -> None:
    """Other appliance types never get a door or a rapid cooling sensor."""
    await setup_entry(
        hass,
        address=OTHER_ADDRESS,
        title=title,
        device_type=device_type,
        serial_tail=None,
    )

    await inject_payload(hass, frame, address=OTHER_ADDRESS)

    # The frame was decoded: the appliance type sensor is registered.
    assert "device_type" in registered_keys(hass, SENSOR_DOMAIN, OTHER_ADDRESS)
    keys = registered_keys(hass, BINARY_SENSOR_DOMAIN, OTHER_ADDRESS)
    assert keys == expected_keys
    assert not keys & REFRIGERATOR_KEYS


async def test_other_appliance_does_not_affect_refrigerator(
    hass: HomeAssistant,
) -> None:
    """Two appliances keep separate binary sensors."""
    await setup_entry(hass)
    await setup_entry(
        hass,
        address=OTHER_ADDRESS,
        title="Samsung Washer",
        device_type=0x20,
        serial_tail=None,
    )

    await inject_payload(hass, FRIDGE_DOOR_OPEN)
    await inject_payload(hass, WASHER_RUNNING, address=OTHER_ADDRESS)
    await inject_payload(hass, FRIDGE_420C)

    assert state_of(hass, KEY_DOOR) == STATE_ON
    assert registered_keys(hass, BINARY_SENSOR_DOMAIN, FRIDGE_ADDRESS) == {
        *REFRIGERATOR_KEYS,
        KEY_SMARTTHINGS_ONBOARDED,
    }
    assert registered_keys(hass, BINARY_SENSOR_DOMAIN, OTHER_ADDRESS) == {
        "smart_control",
        "power",
    }


async def test_repeated_frames_do_not_duplicate_entities(hass: HomeAssistant) -> None:
    """Hearing the same frames over and over neither adds nor rewrites entities."""
    entry = await setup_entry(hass)
    await inject_payload(hass, FRIDGE_420C)
    await inject_payload(hass, FRIDGE_IDLE)

    registry = er.async_get(hass)
    entities = {
        entity.entity_id: entity.unique_id
        for entity in er.async_entries_for_config_entry(registry, entry.entry_id)
        if entity.domain == BINARY_SENSOR_DOMAIN
    }
    assert sorted(entities.values()) == sorted(
        f"{FRIDGE_ADDRESS}-{key}"
        for key in (*REFRIGERATOR_KEYS, KEY_SMARTTHINGS_ONBOARDED)
    )
    states = sorted(hass.states.async_entity_ids(BINARY_SENSOR_DOMAIN))
    assert len(states) == 3
    changes: list[Event[EventStateChangedData]] = []

    @callback
    def record_change(event: Event[EventStateChangedData]) -> None:
        if event.data["entity_id"].startswith(f"{BINARY_SENSOR_DOMAIN}."):
            changes.append(event)

    hass.bus.async_listen(EVENT_STATE_CHANGED, record_change)

    for _ in range(5):
        # Identical consecutive frames, then the alternation seen on the air.
        await inject_payload(hass, FRIDGE_IDLE)
        await inject_payload(hass, FRIDGE_IDLE)
        await inject_payload(hass, FRIDGE_420C)
        await inject_payload(hass, FRIDGE_IDLE_WITH_SCAN_RSP)
        await inject_payload(hass, FRIDGE_420C_WITH_SCAN_RSP)
        await inject_payload(hass, SCAN_RSP)

    assert {
        entity.entity_id: entity.unique_id
        for entity in er.async_entries_for_config_entry(registry, entry.entry_id)
        if entity.domain == BINARY_SENSOR_DOMAIN
    } == entities
    assert sorted(hass.states.async_entity_ids(BINARY_SENSOR_DOMAIN)) == states
    assert changes == []
    assert (
        len(dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)) == 1
    )

    # The sensors are still live after all the repeats.
    await inject_payload(hass, FRIDGE_DOOR_OPEN)
    assert state_of(hass, KEY_DOOR) == STATE_ON
    assert [event.data["entity_id"] for event in changes] == [
        entity_id_for(hass, KEY_DOOR)
    ]
