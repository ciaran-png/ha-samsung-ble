"""Tests for the Samsung Appliances BLE sensor platform (refrigerator)."""

from collections.abc import Generator
from datetime import timedelta
import logging
import time
from typing import Any
from unittest.mock import patch

from habluetooth.const import (
    FALLBACK_MAXIMUM_STALE_ADVERTISEMENT_SECONDS,
    UNAVAILABLE_TRACK_SECONDS,
)
import pytest

from custom_components.samsung_ble.const import (
    CONF_DEVICE_TYPE,
    CONF_SERIAL_TAIL,
    DOMAIN,
)
from custom_components.samsung_ble.coordinator import SamsungBleData
from custom_components.samsung_ble.protocol import SamsungAppliance
from custom_components.samsung_ble.sensor import (
    SENSOR_DESCRIPTIONS,
    _canonical_description,
    sensor_values,
)
from homeassistant.components.bluetooth.passive_update_processor import STORAGE_KEY
from homeassistant.components.sensor import (
    ATTR_OPTIONS,
    ATTR_STATE_CLASS,
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
    async_rounded_state,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    ATTR_DEVICE_CLASS,
    ATTR_FRIENDLY_NAME,
    ATTR_UNIT_OF_MEASUREMENT,
    SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    EntityCategory,
    Platform,
    UnitOfTemperature,
)
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_component import DATA_INSTANCES
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import TemperatureConverter
from homeassistant.util.unit_system import (
    METRIC_SYSTEM,
    US_CUSTOMARY_SYSTEM,
    UnitSystem,
)

from . import (
    FRIDGE_420C,
    FRIDGE_420C_WITH_SCAN_RSP,
    FRIDGE_ADDRESS,
    FRIDGE_CELSIUS,
    FRIDGE_DOOR_OPEN,
    FRIDGE_DOOR_OPEN_WITH_SCAN_RSP,
    FRIDGE_IDLE,
    FRIDGE_IDLE_WITH_SCAN_RSP,
    FRIDGE_POWER_COOL,
    FRIDGE_POWER_FREEZE,
    FRIDGE_SETPOINT_36F,
    IMPOSSIBLE_LENGTH_STATUS_ARRAYS,
    SCAN_RSP,
    UNRECOGNISED_STATUS_ARRAYS,
)
from .common import (
    async_restart_home_assistant,
    inject_payload,
    inject_service_info,
    make_service_info,
    patch_bluetooth_time,
    setup_entry,
)
from .helpers import async_fire_time_changed

FRIDGE = "fridge_temperature"
FREEZER = "freezer_temperature"
FLEXZONE = "flexzone_temperature"
SIGNAL_STRENGTH = "signal_strength"
SETUP_ID = "setup_id"
WIFI_MAC = "wifi_mac"
DEVICE_TYPE = "device_type"

DIAGNOSTIC_KEYS = (SIGNAL_STRENGTH, DEVICE_TYPE, SETUP_ID, WIFI_MAC)
NO_READING = (STATE_UNKNOWN, STATE_UNAVAILABLE)

# Refrigerator TLV records (tag, length, value), see the protocol bible.
ICON_POWER_FREEZE = "0201d0"
ICON_POWER_COOL = "0201d1"
ICON_POWER_FLEXZONE = "0201d2"
DOOR_CLOSED = "0301f0"
DOOR_OPEN = "03010f"
QC_HIDE = "0401f0"

ZONE_FREEZER = 0
ZONE_FRIDGE = 1
ZONE_FLEXZONE = 2


def temperature_record(zone: int, value: int, unit: int = 0x22) -> str:
    """Build a tag 0x01 record: zone, temperature + 40, unit (0x22 F, 0x12 C)."""
    return f"0103{zone:02x}{value + 40:02x}{unit:02x}"


def fridge_frame(*records: str) -> bytes:
    """Build a 24-byte refrigerator 0x421F payload from TLV records."""
    body = bytes.fromhex("".join(records))
    payload = b"\x42\x1f\x00\x00" + bytes([len(records)]) + body
    assert len(payload) <= 24
    return payload.ljust(24, b"\xff")


FRIDGE_37F = temperature_record(ZONE_FRIDGE, 37)
FREEZER_0F = temperature_record(ZONE_FREEZER, 0)

# Power Cool and Power Freeze at the same time: no temperature record at all.
FRIDGE_POWER_COOL_AND_FREEZE = fridge_frame(
    ICON_POWER_COOL, ICON_POWER_FREEZE, DOOR_CLOSED, QC_HIDE
)
FRIDGE_POWER_COOL_DOOR_OPEN = fridge_frame(
    ICON_POWER_COOL, FREEZER_0F, DOOR_OPEN, QC_HIDE
)
FRIDGE_POWER_FREEZE_DOOR_OPEN = fridge_frame(
    FRIDGE_37F, ICON_POWER_FREEZE, DOOR_OPEN, QC_HIDE
)
# Power Cool while the freezer setpoint is changed to -2 F.
FRIDGE_POWER_COOL_FREEZER_MINUS_2F = fridge_frame(
    ICON_POWER_COOL, temperature_record(ZONE_FREEZER, -2), DOOR_CLOSED, QC_HIDE
)
# Power Freeze while the fridge setpoint is changed to 36 F.
FRIDGE_POWER_FREEZE_FRIDGE_36F = fridge_frame(
    temperature_record(ZONE_FRIDGE, 36), ICON_POWER_FREEZE, DOOR_CLOSED, QC_HIDE
)
# Models with a third compartment: FlexZone at 30 F (no room left for tag 0x04).
FRIDGE_FLEXZONE = fridge_frame(
    FRIDGE_37F, FREEZER_0F, temperature_record(ZONE_FLEXZONE, 30), DOOR_CLOSED
)
FRIDGE_FLEXZONE_POWER = fridge_frame(
    FRIDGE_37F, FREEZER_0F, ICON_POWER_FLEXZONE, DOOR_CLOSED
)
# A temperature record for a zone this integration has no entity for.
FRIDGE_ZONE_3 = fridge_frame(
    FRIDGE_37F, FREEZER_0F, temperature_record(3, 30), DOOR_CLOSED
)
# Complete idle frames (no mode icon) in which a compartment is missing.
FRIDGE_ONLY_FREEZER = fridge_frame(FREEZER_0F, DOOR_CLOSED, QC_HIDE)
FRIDGE_ONLY_FRIDGE = fridge_frame(FRIDGE_37F, DOOR_CLOSED, QC_HIDE)
FRIDGE_NO_COMPARTMENT = fridge_frame(DOOR_CLOSED, QC_HIDE)
# Celsius frame while Power Cool hides the fridge compartment: freezer -18 C.
FRIDGE_POWER_COOL_CELSIUS = fridge_frame(
    ICON_POWER_COOL,
    temperature_record(ZONE_FREEZER, -18, 0x12),
    DOOR_CLOSED,
    QC_HIDE,
)

# Celsius frame while Power Freeze hides the freezer compartment: fridge 3 C.
FRIDGE_POWER_FREEZE_CELSIUS = fridge_frame(
    temperature_record(ZONE_FRIDGE, 3, 0x12),
    ICON_POWER_FREEZE,
    DOOR_CLOSED,
    QC_HIDE,
)

assert fridge_frame(FRIDGE_37F, FREEZER_0F, DOOR_CLOSED, QC_HIDE) == FRIDGE_IDLE
assert fridge_frame(ICON_POWER_COOL, FREEZER_0F, DOOR_CLOSED, QC_HIDE) == (
    FRIDGE_POWER_COOL
)
assert fridge_frame(FRIDGE_37F, ICON_POWER_FREEZE, DOOR_CLOSED, QC_HIDE) == (
    FRIDGE_POWER_FREEZE
)


def raw_advertisement(*payloads: bytes) -> bytes:
    """Build raw advertising data: flags + one 0x0075 structure per payload."""
    return b"\x02\x01\x04" + b"".join(
        bytes([len(payload) + 3, 0xFF, 0x75, 0x00]) + payload for payload in payloads
    )


@pytest.fixture
def entity_registry_enabled_by_default() -> Generator[None]:
    """Enable every entity in the registry, as the Home Assistant core fixture.

    pytest-homeassistant-custom-component does not ship this core fixture.
    """
    with patch(
        "homeassistant.helpers.entity.Entity.entity_registry_enabled_default",
        return_value=True,
    ):
        yield


@pytest.fixture
def us_customary_units(hass: HomeAssistant) -> None:
    """Run Home Assistant with Fahrenheit as its temperature unit."""
    hass.config.units = US_CUSTOMARY_SYSTEM


def unique_id(key: str) -> str:
    """Return the unique id of an entity of the refrigerator."""
    return f"{FRIDGE_ADDRESS}-{key}"


def get_entity_id(
    hass: HomeAssistant, key: str, platform: Platform = Platform.SENSOR
) -> str | None:
    """Return the entity id registered for a key, if any."""
    return er.async_get(hass).async_get_entity_id(platform, DOMAIN, unique_id(key))


def sensor_state(hass: HomeAssistant, key: str) -> str:
    """Return the state string of the sensor registered for a key."""
    entity_id = get_entity_id(hass, key)
    assert entity_id is not None, f"no entity registered for {key}"
    state = hass.states.get(entity_id)
    assert state is not None, f"{entity_id} has no state"
    return state.state


def temperature(hass: HomeAssistant, key: str) -> float:
    """Return the numeric state of a temperature sensor."""
    state = sensor_state(hass, key)
    assert state not in NO_READING, f"{key} is {state}"
    return float(state)


def native_fahrenheit(hass: HomeAssistant, key: str) -> float:
    """Return a temperature sensor's reading in Fahrenheit, whatever its unit."""
    entity_id = get_entity_id(hass, key)
    assert entity_id is not None, f"no entity registered for {key}"
    state = hass.states.get(entity_id)
    assert state is not None, f"{entity_id} has no state"
    assert state.state not in NO_READING, f"{key} is {state.state}"
    return TemperatureConverter.convert(
        float(state.state),
        state.attributes[ATTR_UNIT_OF_MEASUREMENT],
        UnitOfTemperature.FAHRENHEIT,
    )


def fahrenheit_to_celsius(value: float) -> float:
    """Convert a native Fahrenheit value to the metric state Home Assistant shows."""
    return TemperatureConverter.convert(
        value, UnitOfTemperature.FAHRENHEIT, UnitOfTemperature.CELSIUS
    )


def from_fahrenheit(hass: HomeAssistant, value: float) -> float:
    """Convert a native Fahrenheit value to the unit Home Assistant shows."""
    return TemperatureConverter.convert(
        value, UnitOfTemperature.FAHRENHEIT, hass.config.units.temperature_unit
    )


def celsius_to_fahrenheit(value: float) -> float:
    """Convert a native Celsius value to the US customary state."""
    return TemperatureConverter.convert(
        value, UnitOfTemperature.CELSIUS, UnitOfTemperature.FAHRENHEIT
    )


# --- Temperature entities -------------------------------------------------------


@pytest.mark.parametrize(
    ("key", "entity_id", "name", "fahrenheit"),
    [
        (
            FRIDGE,
            "sensor.samsung_refrigerator_7c4e_fridge_temperature",
            "Samsung Refrigerator (7C4E) Fridge temperature",
            37,
        ),
        (
            FREEZER,
            "sensor.samsung_refrigerator_7c4e_freezer_temperature",
            "Samsung Refrigerator (7C4E) Freezer temperature",
            0,
        ),
    ],
)
async def test_temperature_sensors_created(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    key: str,
    entity_id: str,
    name: str,
    fahrenheit: int,
) -> None:
    """The first status frame creates a temperature sensor per compartment."""
    entry = await setup_entry(hass)
    assert hass.states.get(entity_id) is None

    await inject_payload(hass, FRIDGE_IDLE)

    assert get_entity_id(hass, key) == entity_id
    state = hass.states.get(entity_id)
    assert state is not None
    # The appliance reports Fahrenheit; the metric test instance shows Celsius.
    assert float(state.state) == pytest.approx(fahrenheit_to_celsius(fahrenheit))
    assert state.attributes[ATTR_UNIT_OF_MEASUREMENT] == UnitOfTemperature.CELSIUS
    assert state.attributes[ATTR_DEVICE_CLASS] == SensorDeviceClass.TEMPERATURE
    assert state.attributes[ATTR_STATE_CLASS] == SensorStateClass.MEASUREMENT
    assert state.attributes[ATTR_FRIENDLY_NAME] == name

    registry_entry = entity_registry.async_get(entity_id)
    assert registry_entry is not None
    assert registry_entry.config_entry_id == entry.entry_id
    assert registry_entry.unique_id == unique_id(key)
    assert registry_entry.translation_key == key
    assert registry_entry.original_device_class == SensorDeviceClass.TEMPERATURE
    assert registry_entry.entity_category is None
    assert registry_entry.disabled_by is None
    # Whole Fahrenheit degrees are converted, so one decimal is shown.
    assert registry_entry.options["sensor"]["suggested_display_precision"] == 1


def display_precision(hass: HomeAssistant, key: str) -> int | None:
    """Return the display precision the entity registry holds for a sensor."""
    entity_id = get_entity_id(hass, key)
    assert entity_id is not None, f"no entity registered for {key}"
    registry_entry = er.async_get(hass).async_get(entity_id)
    assert registry_entry is not None
    return registry_entry.options.get("sensor", {}).get("suggested_display_precision")


def shown_state(hass: HomeAssistant, key: str) -> str:
    """Return a sensor's state rounded for display, as the frontend shows it."""
    entity_id = get_entity_id(hass, key)
    assert entity_id is not None, f"no entity registered for {key}"
    state = hass.states.get(entity_id)
    assert state is not None, f"{entity_id} has no state"
    return async_rounded_state(hass, entity_id, state)


def native_unit(hass: HomeAssistant, key: str) -> str | None:
    """Return the unit the sensor entity itself reports its value in."""
    entity_id = get_entity_id(hass, key)
    assert entity_id is not None, f"no entity registered for {key}"
    entity = hass.data[DATA_INSTANCES][Platform.SENSOR].get_entity(entity_id)
    assert isinstance(entity, SensorEntity)
    return entity.native_unit_of_measurement


def temperature_sensors(
    hass: HomeAssistant,
) -> dict[str, tuple[str, str | None, str | None]]:
    """Return shown state, shown unit and native unit of both compartments."""
    shown: dict[str, tuple[str, str | None, str | None]] = {}
    for key in (FRIDGE, FREEZER):
        entity_id = get_entity_id(hass, key)
        assert entity_id is not None, f"no entity registered for {key}"
        state = hass.states.get(entity_id)
        assert state is not None, f"{entity_id} has no state"
        shown[key] = (
            async_rounded_state(hass, entity_id, state),
            state.attributes.get(ATTR_UNIT_OF_MEASUREMENT),
            native_unit(hass, key),
        )
    return shown


@pytest.mark.parametrize("key", [FRIDGE, FREEZER])
@pytest.mark.parametrize(
    ("units", "payload", "precision"),
    [
        pytest.param(METRIC_SYSTEM, FRIDGE_CELSIUS, 0, id="celsius_on_metric"),
        pytest.param(
            US_CUSTOMARY_SYSTEM, FRIDGE_IDLE, 0, id="fahrenheit_on_us_customary"
        ),
        pytest.param(METRIC_SYSTEM, FRIDGE_IDLE, 1, id="fahrenheit_on_metric"),
        pytest.param(
            US_CUSTOMARY_SYSTEM, FRIDGE_CELSIUS, 1, id="celsius_on_us_customary"
        ),
    ],
)
async def test_temperature_display_precision(
    hass: HomeAssistant, units: UnitSystem, payload: bytes, precision: int, key: str
) -> None:
    """Whole degrees get a decimal only when Home Assistant converts the unit."""
    hass.config.units = units
    await setup_entry(hass)

    await inject_payload(hass, payload)

    assert display_precision(hass, key) == precision


@pytest.mark.parametrize(
    ("payload", "shown"),
    [
        pytest.param(FRIDGE_SETPOINT_36F, "2.2", id="36F"),
        pytest.param(FRIDGE_IDLE, "2.8", id="37F"),
        pytest.param(
            fridge_frame(
                temperature_record(ZONE_FRIDGE, 38), FREEZER_0F, DOOR_CLOSED, QC_HIDE
            ),
            "3.3",
            id="38F",
        ),
    ],
)
async def test_converted_setpoints_stay_distinguishable(
    hass: HomeAssistant, payload: bytes, shown: str
) -> None:
    """Neighbouring Fahrenheit setpoints are not shown as the same Celsius value."""
    await setup_entry(hass)
    await inject_payload(hass, payload)

    entity_id = get_entity_id(hass, FRIDGE)
    assert entity_id is not None
    state = hass.states.get(entity_id)
    assert state is not None
    assert async_rounded_state(hass, entity_id, state) == shown


@pytest.mark.usefixtures("us_customary_units")
async def test_display_precision_follows_unit_chosen_for_entity(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    """A unit the user picks for one sensor is a conversion as well."""
    await setup_entry(hass)
    await inject_payload(hass, FRIDGE_IDLE)
    assert display_precision(hass, FRIDGE) == 0
    entity_id = get_entity_id(hass, FRIDGE)
    assert entity_id is not None

    entity_registry.async_update_entity_options(
        entity_id, Platform.SENSOR, {"unit_of_measurement": UnitOfTemperature.CELSIUS}
    )
    await hass.async_block_till_done()

    assert display_precision(hass, FRIDGE) == 1
    assert display_precision(hass, FREEZER) == 0
    assert temperature(hass, FRIDGE) == pytest.approx(fahrenheit_to_celsius(37))


@pytest.mark.parametrize("key", [FRIDGE, FREEZER])
@pytest.mark.parametrize(
    ("units", "first", "second", "precision", "shown"),
    [
        pytest.param(
            METRIC_SYSTEM,
            FRIDGE_CELSIUS,
            FRIDGE_IDLE,
            1,
            {FRIDGE: "2.8", FREEZER: "-17.8"},
            id="metric-C->F",
        ),
        pytest.param(
            METRIC_SYSTEM,
            FRIDGE_IDLE,
            FRIDGE_CELSIUS,
            0,
            {FRIDGE: "3", FREEZER: "-18"},
            id="metric-F->C",
        ),
        pytest.param(
            US_CUSTOMARY_SYSTEM,
            FRIDGE_CELSIUS,
            FRIDGE_IDLE,
            0,
            {FRIDGE: "37", FREEZER: "0"},
            id="us_customary-C->F",
        ),
        pytest.param(
            US_CUSTOMARY_SYSTEM,
            FRIDGE_IDLE,
            FRIDGE_CELSIUS,
            1,
            {FRIDGE: "37.4", FREEZER: "-0.4"},
            id="us_customary-F->C",
        ),
    ],
)
async def test_display_precision_follows_panel_unit_switch(
    hass: HomeAssistant,
    units: UnitSystem,
    first: bytes,
    second: bytes,
    precision: int,
    shown: dict[str, str],
    key: str,
) -> None:
    """Switching the panel unit while Home Assistant runs updates the precision."""
    hass.config.units = units
    await setup_entry(hass)
    await inject_payload(hass, first)
    assert display_precision(hass, key) == 1 - precision

    await inject_payload(hass, second)

    # No reload in between: the stored precision follows the native unit, so
    # converted whole degrees get their decimal and unconverted ones lose it.
    assert display_precision(hass, key) == precision
    assert shown_state(hass, key) == shown[key]

    # And back again.
    await inject_payload(hass, first)
    assert display_precision(hass, key) == 1 - precision


@pytest.mark.parametrize(
    ("fahrenheit", "shown"), [(36, "2.2"), (37, "2.8"), (38, "3.3")]
)
async def test_setpoints_stay_distinguishable_after_switch_to_fahrenheit(
    hass: HomeAssistant, fahrenheit: int, shown: str
) -> None:
    """A Celsius panel switched to Fahrenheit does not show 36-38 F as 2 / 3 / 3 C."""
    await setup_entry(hass)
    await inject_payload(hass, FRIDGE_CELSIUS)
    assert shown_state(hass, FRIDGE) == "3"

    await inject_payload(
        hass,
        fridge_frame(
            temperature_record(ZONE_FRIDGE, fahrenheit),
            FREEZER_0F,
            DOOR_CLOSED,
            QC_HIDE,
        ),
    )

    assert shown_state(hass, FRIDGE) == shown


async def test_display_precision_untouched_without_unit_change(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    """A new reading in the same unit never writes the entity registry."""
    await setup_entry(hass)
    await inject_payload(hass, FRIDGE_IDLE)
    entity_id = get_entity_id(hass, FRIDGE)
    assert entity_id is not None
    before = entity_registry.async_get(entity_id)

    await inject_payload(hass, FRIDGE_SETPOINT_36F)
    await inject_payload(hass, FRIDGE_POWER_COOL)

    assert entity_registry.async_get(entity_id) is before


@pytest.mark.skipif(
    hasattr(SensorEntity, "internal_original_unit_of_measurement"),
    reason="Home Assistant 2027.1 and newer update the precision themselves",
)
@pytest.mark.parametrize(
    ("first", "second", "stale_precision", "unit", "shown"),
    [
        pytest.param(
            FRIDGE_IDLE,
            fridge_frame(
                temperature_record(ZONE_FRIDGE, 3, 0x12),
                temperature_record(ZONE_FREEZER, -18, 0x12),
                DOOR_OPEN,
                QC_HIDE,
            ),
            1,
            UnitOfTemperature.CELSIUS,
            {FRIDGE: 3, FREEZER: -18},
            id="F->C",
        ),
        pytest.param(
            FRIDGE_CELSIUS,
            FRIDGE_DOOR_OPEN,
            0,
            UnitOfTemperature.FAHRENHEIT,
            {FRIDGE: fahrenheit_to_celsius(37), FREEZER: fahrenheit_to_celsius(0)},
            id="C->F",
        ),
    ],
)
async def test_unit_switch_without_precision_method_of_sensor_platform(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    first: bytes,
    second: bytes,
    stale_precision: int,
    unit: UnitOfTemperature,
    shown: dict[str, float],
) -> None:
    """A Home Assistant without the private method only costs the precision."""
    await setup_entry(hass)
    await inject_payload(hass, first)
    door = get_entity_id(hass, "door", Platform.BINARY_SENSOR)
    assert door is not None
    assert hass.states.get(door).state == STATE_OFF
    assert display_precision(hass, FRIDGE) == stale_precision
    # From here on the sensor platform has no such method, as a later release
    # may not. It is needed up to here: the platform itself calls it when an
    # entity is added.
    monkeypatch.delattr(SensorEntity, "_update_suggested_precision", raising=False)

    await inject_payload(hass, second)

    # Every entity was still written, in the new unit ...
    assert {key: temperature(hass, key) for key in shown} == pytest.approx(shown)
    assert {key: native_unit(hass, key) for key in shown} == dict.fromkeys(shown, unit)
    assert hass.states.get(door).state == STATE_ON
    assert [
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.ERROR
    ] == []
    # ... and only the display precision stayed behind.
    assert display_precision(hass, FRIDGE) == stale_precision
    assert display_precision(hass, FREEZER) == stale_precision


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_other_sensors_keep_their_display_precision(hass: HomeAssistant) -> None:
    """Only temperatures get the extra decimal."""
    await setup_entry(hass)
    await inject_payload(hass, FRIDGE_IDLE)

    assert display_precision(hass, SIGNAL_STRENGTH) is None
    assert display_precision(hass, DEVICE_TYPE) is None


async def test_temperature_states_metric(hass: HomeAssistant) -> None:
    """Native Fahrenheit readings are converted to Celsius on a metric instance."""
    await setup_entry(hass)
    await inject_payload(hass, FRIDGE_IDLE)

    assert temperature(hass, FRIDGE) == pytest.approx(2.78, abs=0.005)
    assert temperature(hass, FREEZER) == pytest.approx(-17.78, abs=0.005)


@pytest.mark.usefixtures("us_customary_units")
async def test_temperature_states_us_customary(hass: HomeAssistant) -> None:
    """With US customary units the Fahrenheit readings are shown unconverted."""
    await setup_entry(hass)
    await inject_payload(hass, FRIDGE_IDLE)

    for key, expected in ((FRIDGE, "37"), (FREEZER, "0")):
        entity_id = get_entity_id(hass, key)
        assert entity_id is not None
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.state == expected
        assert (
            state.attributes[ATTR_UNIT_OF_MEASUREMENT] == UnitOfTemperature.FAHRENHEIT
        )


async def test_only_refrigerator_sensors_are_created(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    """A two-compartment refrigerator gets no FlexZone or laundry sensors."""
    entry = await setup_entry(hass)
    await inject_payload(hass, FRIDGE_IDLE)
    await inject_payload(hass, FRIDGE_420C)

    sensors = {
        registry_entry.unique_id
        for registry_entry in er.async_entries_for_config_entry(
            entity_registry, entry.entry_id
        )
        if registry_entry.domain == Platform.SENSOR
    }
    assert sensors == {unique_id(key) for key in (FRIDGE, FREEZER, *DIAGNOSTIC_KEYS)}


@pytest.mark.usefixtures("us_customary_units")
async def test_setpoint_change(hass: HomeAssistant) -> None:
    """Changing the fridge setpoint 37 -> 36 -> 37 F is followed."""
    await setup_entry(hass)

    await inject_payload(hass, FRIDGE_IDLE)
    assert sensor_state(hass, FRIDGE) == "37"
    assert sensor_state(hass, FREEZER) == "0"

    await inject_payload(hass, FRIDGE_SETPOINT_36F)
    assert sensor_state(hass, FRIDGE) == "36"
    assert sensor_state(hass, FREEZER) == "0"

    await inject_payload(hass, FRIDGE_IDLE)
    assert sensor_state(hass, FRIDGE) == "37"
    assert sensor_state(hass, FREEZER) == "0"


async def test_setpoint_change_metric(hass: HomeAssistant) -> None:
    """A setpoint change is converted to Celsius on a metric instance."""
    await setup_entry(hass)
    await inject_payload(hass, FRIDGE_IDLE)
    await inject_payload(hass, FRIDGE_SETPOINT_36F)

    assert temperature(hass, FRIDGE) == pytest.approx(fahrenheit_to_celsius(36))
    assert temperature(hass, FREEZER) == pytest.approx(fahrenheit_to_celsius(0))


async def test_celsius_frame_metric(hass: HomeAssistant) -> None:
    """An appliance set to Celsius reports native Celsius values."""
    await setup_entry(hass)
    await inject_payload(hass, FRIDGE_CELSIUS)

    for key, expected in ((FRIDGE, "3"), (FREEZER, "-18")):
        entity_id = get_entity_id(hass, key)
        assert entity_id is not None
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.state == expected
        assert state.attributes[ATTR_UNIT_OF_MEASUREMENT] == UnitOfTemperature.CELSIUS


@pytest.mark.usefixtures("us_customary_units")
async def test_celsius_frame_us_customary(hass: HomeAssistant) -> None:
    """Native Celsius values are converted to Fahrenheit on a US instance."""
    await setup_entry(hass)
    await inject_payload(hass, FRIDGE_CELSIUS)

    assert temperature(hass, FRIDGE) == pytest.approx(celsius_to_fahrenheit(3))
    assert temperature(hass, FREEZER) == pytest.approx(celsius_to_fahrenheit(-18))


@pytest.mark.parametrize(
    ("first", "second", "expected_celsius"),
    [
        pytest.param(FRIDGE_IDLE, FRIDGE_CELSIUS, {FRIDGE: 3, FREEZER: -18}, id="F->C"),
        pytest.param(
            FRIDGE_CELSIUS,
            FRIDGE_IDLE,
            {FRIDGE: fahrenheit_to_celsius(37), FREEZER: fahrenheit_to_celsius(0)},
            id="C->F",
        ),
    ],
)
async def test_unit_switch_on_live_entity(
    hass: HomeAssistant,
    first: bytes,
    second: bytes,
    expected_celsius: dict[str, float],
) -> None:
    """Switching the panel unit updates the native unit of existing sensors."""
    await setup_entry(hass)
    await inject_payload(hass, first)
    await inject_payload(hass, second)

    # The metric instance shows Celsius either way, so a stale native unit
    # shows up as a wrongly converted value (3 C read as 3 F is -16.1 C).
    for key, expected in expected_celsius.items():
        assert temperature(hass, key) == pytest.approx(expected), key


@pytest.mark.usefixtures("us_customary_units")
async def test_unit_switch_on_live_entity_us_customary(hass: HomeAssistant) -> None:
    """After a switch to Celsius a US instance converts the Celsius values."""
    await setup_entry(hass)
    await inject_payload(hass, FRIDGE_IDLE)
    assert sensor_state(hass, FRIDGE) == "37"

    await inject_payload(hass, FRIDGE_CELSIUS)

    assert temperature(hass, FRIDGE) == pytest.approx(celsius_to_fahrenheit(3))
    assert temperature(hass, FREEZER) == pytest.approx(celsius_to_fahrenheit(-18))


@pytest.mark.parametrize(
    ("units", "rapid", "rapid_celsius", "before", "window", "after"),
    [
        pytest.param(
            US_CUSTOMARY_SYSTEM,
            FRIDGE_POWER_COOL,
            FRIDGE_POWER_COOL_CELSIUS,
            {FRIDGE: ("37", "°F", "°F"), FREEZER: ("0", "°F", "°F")},
            # The hidden fridge keeps its Fahrenheit reading; the freezer is
            # read in Celsius and converted with a decimal.
            {FRIDGE: ("37", "°F", "°F"), FREEZER: ("-0.4", "°F", "°C")},
            {FRIDGE: ("37.4", "°F", "°C"), FREEZER: ("-0.4", "°F", "°C")},
            id="power_cool-us_customary",
        ),
        pytest.param(
            METRIC_SYSTEM,
            FRIDGE_POWER_COOL,
            FRIDGE_POWER_COOL_CELSIUS,
            {FRIDGE: ("2.8", "°C", "°F"), FREEZER: ("-17.8", "°C", "°F")},
            {FRIDGE: ("2.8", "°C", "°F"), FREEZER: ("-18", "°C", "°C")},
            {FRIDGE: ("3", "°C", "°C"), FREEZER: ("-18", "°C", "°C")},
            id="power_cool-metric",
        ),
        pytest.param(
            US_CUSTOMARY_SYSTEM,
            FRIDGE_POWER_FREEZE,
            FRIDGE_POWER_FREEZE_CELSIUS,
            {FRIDGE: ("37", "°F", "°F"), FREEZER: ("0", "°F", "°F")},
            # The hidden freezer keeps its Fahrenheit reading.
            {FRIDGE: ("37.4", "°F", "°C"), FREEZER: ("0", "°F", "°F")},
            {FRIDGE: ("37.4", "°F", "°C"), FREEZER: ("-0.4", "°F", "°C")},
            id="power_freeze-us_customary",
        ),
        pytest.param(
            METRIC_SYSTEM,
            FRIDGE_POWER_FREEZE,
            FRIDGE_POWER_FREEZE_CELSIUS,
            {FRIDGE: ("2.8", "°C", "°F"), FREEZER: ("-17.8", "°C", "°F")},
            {FRIDGE: ("3", "°C", "°C"), FREEZER: ("-17.8", "°C", "°F")},
            {FRIDGE: ("3", "°C", "°C"), FREEZER: ("-18", "°C", "°C")},
            id="power_freeze-metric",
        ),
    ],
)
async def test_unit_switch_during_rapid_mode_on_live_entities(
    hass: HomeAssistant,
    units: UnitSystem,
    rapid: bytes,
    rapid_celsius: bytes,
    before: dict[str, tuple[str, str, str]],
    window: dict[str, tuple[str, str, str]],
    after: dict[str, tuple[str, str, str]],
) -> None:
    """While a rapid mode hides a compartment, each sensor keeps its own unit.

    Every expectation is the state as shown, the unit it is shown in and the
    unit the entity reads the appliance in.
    """
    hass.config.units = units
    await setup_entry(hass)
    await inject_payload(hass, FRIDGE_IDLE)
    assert temperature_sensors(hass) == before

    await inject_payload(hass, rapid)
    assert temperature_sensors(hass) == before

    # The panel is switched to Celsius: only the visible compartment says so,
    # and the two sensors have different native units until the mode ends.
    await inject_payload(hass, rapid_celsius)
    assert temperature_sensors(hass) == window

    # The identity burst in between changes nothing.
    await inject_payload(hass, FRIDGE_420C)
    assert temperature_sensors(hass) == window

    # The rapid mode ends: both compartments are read in Celsius.
    await inject_payload(hass, FRIDGE_CELSIUS)
    assert temperature_sensors(hass) == after


# --- Power Cool / Power Freeze retention ----------------------------------------


@pytest.mark.usefixtures("us_customary_units")
async def test_power_cool_retains_fridge_temperature(hass: HomeAssistant) -> None:
    """Power Cool hides the fridge record; its last temperature is kept."""
    await setup_entry(hass)
    await inject_payload(hass, FRIDGE_IDLE)
    assert sensor_state(hass, FRIDGE) == "37"
    assert sensor_state(hass, FREEZER) == "0"

    await inject_payload(hass, FRIDGE_POWER_COOL)
    assert sensor_state(hass, FRIDGE) == "37"
    assert sensor_state(hass, FREEZER) == "0"

    # The freezer keeps updating while the fridge reading is retained.
    await inject_payload(hass, FRIDGE_POWER_COOL_FREEZER_MINUS_2F)
    assert sensor_state(hass, FRIDGE) == "37"
    assert sensor_state(hass, FREEZER) == "-2"

    await inject_payload(hass, FRIDGE_POWER_COOL)
    assert sensor_state(hass, FRIDGE) == "37"
    assert sensor_state(hass, FREEZER) == "0"

    # Power Cool ends: the fridge record is back, with a new setpoint.
    await inject_payload(hass, FRIDGE_SETPOINT_36F)
    assert sensor_state(hass, FRIDGE) == "36"
    assert sensor_state(hass, FREEZER) == "0"

    await inject_payload(hass, FRIDGE_IDLE)
    assert sensor_state(hass, FRIDGE) == "37"
    assert sensor_state(hass, FREEZER) == "0"


@pytest.mark.usefixtures("us_customary_units")
async def test_power_freeze_retains_freezer_temperature(hass: HomeAssistant) -> None:
    """Power Freeze hides the freezer record; its last temperature is kept."""
    await setup_entry(hass)
    await inject_payload(hass, FRIDGE_IDLE)

    await inject_payload(hass, FRIDGE_POWER_FREEZE)
    assert sensor_state(hass, FRIDGE) == "37"
    assert sensor_state(hass, FREEZER) == "0"

    # The fridge keeps updating while the freezer reading is retained.
    await inject_payload(hass, FRIDGE_POWER_FREEZE_FRIDGE_36F)
    assert sensor_state(hass, FRIDGE) == "36"
    assert sensor_state(hass, FREEZER) == "0"

    await inject_payload(hass, FRIDGE_POWER_FREEZE)
    assert sensor_state(hass, FRIDGE) == "37"
    assert sensor_state(hass, FREEZER) == "0"

    await inject_payload(hass, FRIDGE_IDLE)
    assert sensor_state(hass, FRIDGE) == "37"
    assert sensor_state(hass, FREEZER) == "0"


async def test_power_cool_retention_metric(hass: HomeAssistant) -> None:
    """The retained temperature stays a converted number on a metric instance."""
    await setup_entry(hass)
    await inject_payload(hass, FRIDGE_IDLE)
    await inject_payload(hass, FRIDGE_POWER_COOL)

    assert temperature(hass, FRIDGE) == pytest.approx(fahrenheit_to_celsius(37))
    assert temperature(hass, FREEZER) == pytest.approx(fahrenheit_to_celsius(0))


@pytest.mark.usefixtures("us_customary_units")
async def test_power_cool_and_power_freeze_together(hass: HomeAssistant) -> None:
    """With both rapid modes on no temperature is broadcast; both are kept."""
    await setup_entry(hass)
    await inject_payload(hass, FRIDGE_SETPOINT_36F)

    await inject_payload(hass, FRIDGE_POWER_COOL_AND_FREEZE)
    assert sensor_state(hass, FRIDGE) == "36"
    assert sensor_state(hass, FREEZER) == "0"

    # One mode ends, then the other.
    await inject_payload(hass, FRIDGE_POWER_FREEZE)
    assert sensor_state(hass, FRIDGE) == "37"
    assert sensor_state(hass, FREEZER) == "0"

    await inject_payload(hass, FRIDGE_POWER_COOL_AND_FREEZE)
    assert sensor_state(hass, FRIDGE) == "37"
    assert sensor_state(hass, FREEZER) == "0"

    await inject_payload(hass, FRIDGE_POWER_COOL_FREEZER_MINUS_2F)
    assert sensor_state(hass, FRIDGE) == "37"
    assert sensor_state(hass, FREEZER) == "-2"

    await inject_payload(hass, FRIDGE_IDLE)
    assert sensor_state(hass, FRIDGE) == "37"
    assert sensor_state(hass, FREEZER) == "0"


@pytest.mark.usefixtures("us_customary_units")
@pytest.mark.parametrize(
    ("retained", "expected", "frames"),
    [
        pytest.param(
            FRIDGE,
            "37",
            [
                FRIDGE_POWER_COOL,
                FRIDGE_420C,
                FRIDGE_POWER_COOL_DOOR_OPEN,
                FRIDGE_POWER_COOL,
                SCAN_RSP,
                FRIDGE_POWER_COOL_FREEZER_MINUS_2F,
                FRIDGE_420C_WITH_SCAN_RSP,
                FRIDGE_POWER_COOL_AND_FREEZE,
                FRIDGE_POWER_COOL + SCAN_RSP,
                FRIDGE_POWER_COOL[:9],
                FRIDGE_POWER_COOL_DOOR_OPEN,
                FRIDGE_POWER_COOL_AND_FREEZE,
                FRIDGE_420C,
                FRIDGE_POWER_COOL,
            ],
            id="power_cool",
        ),
        pytest.param(
            FREEZER,
            "0",
            [
                FRIDGE_POWER_FREEZE,
                FRIDGE_420C,
                FRIDGE_POWER_FREEZE_DOOR_OPEN,
                FRIDGE_POWER_FREEZE,
                SCAN_RSP,
                FRIDGE_POWER_FREEZE_FRIDGE_36F,
                FRIDGE_420C_WITH_SCAN_RSP,
                FRIDGE_POWER_COOL_AND_FREEZE,
                FRIDGE_POWER_FREEZE + SCAN_RSP,
                FRIDGE_POWER_FREEZE[:14],
                FRIDGE_POWER_FREEZE_DOOR_OPEN,
                FRIDGE_POWER_COOL_AND_FREEZE,
                FRIDGE_420C,
                FRIDGE_POWER_FREEZE,
            ],
            id="power_freeze",
        ),
    ],
)
async def test_retained_temperature_never_blanks(
    hass: HomeAssistant, retained: str, expected: str, frames: list[bytes]
) -> None:
    """No frame of a long rapid-cooling sequence blanks the hidden zone."""
    await setup_entry(hass)
    await inject_payload(hass, FRIDGE_IDLE)

    retained_entity_id = get_entity_id(hass, retained)
    assert retained_entity_id is not None
    seen: list[str] = []

    @callback
    def record_state(event: Event[EventStateChangedData]) -> None:
        new_state = event.data["new_state"]
        seen.append(STATE_UNAVAILABLE if new_state is None else new_state.state)

    unsubscribe = async_track_state_change_event(
        hass, [retained_entity_id], record_state
    )
    for index, payload in enumerate(frames):
        await inject_payload(hass, payload)
        assert sensor_state(hass, retained) == expected, f"frame {index}"
    await inject_payload(hass, FRIDGE_IDLE)
    unsubscribe()

    assert sensor_state(hass, FRIDGE) == "37"
    assert sensor_state(hass, FREEZER) == "0"
    # Nothing was written in between either: the state never changed at all.
    assert seen == []


@pytest.mark.usefixtures("us_customary_units")
async def test_alternating_modes_never_blank_either_zone(hass: HomeAssistant) -> None:
    """Switching between idle and the rapid modes never yields unknown."""
    await setup_entry(hass)
    await inject_payload(hass, FRIDGE_IDLE)

    entity_ids = [get_entity_id(hass, FRIDGE), get_entity_id(hass, FREEZER)]
    assert None not in entity_ids
    seen: list[str] = []

    @callback
    def record_state(event: Event[EventStateChangedData]) -> None:
        new_state = event.data["new_state"]
        seen.append(STATE_UNAVAILABLE if new_state is None else new_state.state)

    unsubscribe = async_track_state_change_event(hass, entity_ids, record_state)
    for payload in (
        FRIDGE_POWER_COOL,
        FRIDGE_SETPOINT_36F,
        FRIDGE_POWER_FREEZE,
        FRIDGE_POWER_COOL_AND_FREEZE,
        FRIDGE_POWER_COOL_FREEZER_MINUS_2F,
        FRIDGE_POWER_FREEZE_FRIDGE_36F,
        FRIDGE_IDLE,
        FRIDGE_POWER_COOL_AND_FREEZE,
        FRIDGE_DOOR_OPEN,
        FRIDGE_POWER_COOL_DOOR_OPEN,
        FRIDGE_POWER_FREEZE_DOOR_OPEN,
        FRIDGE_IDLE,
    ):
        await inject_payload(hass, payload)
        assert sensor_state(hass, FRIDGE) not in NO_READING
        assert sensor_state(hass, FREEZER) not in NO_READING
    unsubscribe()

    assert seen  # the setpoint changes were written
    assert not set(seen) & set(NO_READING)
    assert sensor_state(hass, FRIDGE) == "37"
    assert sensor_state(hass, FREEZER) == "0"


@pytest.mark.usefixtures("us_customary_units")
async def test_power_cool_active_at_first_setup(hass: HomeAssistant) -> None:
    """A fridge that is first seen during Power Cool has an unknown reading."""
    await setup_entry(hass)

    await inject_payload(hass, FRIDGE_POWER_COOL)

    # The entity exists (the unit is known from the freezer record) and is
    # available; it just has no value yet.
    assert sensor_state(hass, FRIDGE) == STATE_UNKNOWN
    assert sensor_state(hass, FREEZER) == "0"
    entity_id = get_entity_id(hass, FRIDGE)
    assert entity_id is not None
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.attributes[ATTR_UNIT_OF_MEASUREMENT] == UnitOfTemperature.FAHRENHEIT
    assert state.attributes[ATTR_DEVICE_CLASS] == SensorDeviceClass.TEMPERATURE

    await inject_payload(hass, FRIDGE_POWER_COOL_DOOR_OPEN)
    await inject_payload(hass, FRIDGE_420C)
    assert sensor_state(hass, FRIDGE) == STATE_UNKNOWN

    # Power Cool ends.
    await inject_payload(hass, FRIDGE_IDLE)
    assert sensor_state(hass, FRIDGE) == "37"
    assert sensor_state(hass, FREEZER) == "0"


@pytest.mark.usefixtures("us_customary_units")
async def test_power_freeze_active_at_first_setup(hass: HomeAssistant) -> None:
    """A fridge that is first seen during Power Freeze has an unknown freezer."""
    await setup_entry(hass)

    await inject_payload(hass, FRIDGE_POWER_FREEZE)
    assert sensor_state(hass, FRIDGE) == "37"
    assert sensor_state(hass, FREEZER) == STATE_UNKNOWN

    await inject_payload(hass, FRIDGE_IDLE)
    assert sensor_state(hass, FRIDGE) == "37"
    assert sensor_state(hass, FREEZER) == "0"


@pytest.mark.usefixtures("us_customary_units")
async def test_both_modes_active_at_first_setup(hass: HomeAssistant) -> None:
    """Without any temperature record the sensors appear with the first one."""
    await setup_entry(hass)

    # Neither a temperature nor its unit is known yet: nothing may be shown.
    await inject_payload(hass, FRIDGE_POWER_COOL_AND_FREEZE)
    shown = [
        hass.states.get(entity_id)
        for key in (FRIDGE, FREEZER)
        if (entity_id := get_entity_id(hass, key)) is not None
    ]
    assert all(state is None or state.state == STATE_UNKNOWN for state in shown)

    await inject_payload(hass, FRIDGE_POWER_COOL)
    assert sensor_state(hass, FRIDGE) == STATE_UNKNOWN
    assert sensor_state(hass, FREEZER) == "0"

    await inject_payload(hass, FRIDGE_IDLE)
    assert sensor_state(hass, FRIDGE) == "37"
    assert sensor_state(hass, FREEZER) == "0"


# --- Restore --------------------------------------------------------------------


@pytest.mark.parametrize(
    "units",
    [
        pytest.param(US_CUSTOMARY_SYSTEM, id="us_customary"),
        pytest.param(METRIC_SYSTEM, id="metric"),
    ],
)
async def test_restore_across_reload_during_power_cool(
    hass: HomeAssistant, units: UnitSystem
) -> None:
    """Reloading the entry during Power Cool restores the fridge temperature."""
    hass.config.units = units
    entry = await setup_entry(hass)
    await inject_payload(hass, FRIDGE_IDLE)
    await inject_payload(hass, FRIDGE_POWER_COOL)
    assert temperature(hass, FRIDGE) == pytest.approx(from_fahrenheit(hass, 37))

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert sensor_state(hass, FRIDGE) == STATE_UNAVAILABLE

    # The reloaded entry starts from a blank decoder; the only frame it is
    # given (the replayed last advertisement) has no fridge temperature.
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.appliance.temperature("fridge") is None
    assert temperature(hass, FRIDGE) == pytest.approx(from_fahrenheit(hass, 37))
    assert temperature(hass, FREEZER) == pytest.approx(from_fahrenheit(hass, 0))

    await inject_payload(hass, FRIDGE_POWER_COOL_DOOR_OPEN)
    assert temperature(hass, FRIDGE) == pytest.approx(from_fahrenheit(hass, 37))

    await inject_payload(hass, FRIDGE_SETPOINT_36F)
    assert temperature(hass, FRIDGE) == pytest.approx(from_fahrenheit(hass, 36))


@pytest.mark.parametrize(
    "units",
    [
        pytest.param(US_CUSTOMARY_SYSTEM, id="us_customary"),
        pytest.param(METRIC_SYSTEM, id="metric"),
    ],
)
async def test_restore_across_restart_during_power_cool(
    hass: HomeAssistant, hass_storage: dict[str, Any], units: UnitSystem
) -> None:
    """After a restart during Power Cool the fridge temperature is restored."""
    hass.config.units = units
    entry = await setup_entry(hass)
    await inject_payload(hass, FRIDGE_IDLE)
    assert native_fahrenheit(hass, FRIDGE) == pytest.approx(37)
    assert native_fahrenheit(hass, FREEZER) == pytest.approx(0)

    async with async_restart_home_assistant(hass, entry, units) as (
        restarted,
        restarted_entry,
    ):
        # Stopping persisted the native values and the unit.
        stored = hass_storage[STORAGE_KEY]["data"][entry.entry_id][Platform.SENSOR]
        assert stored["entity_data"][f"{FRIDGE}___"] == 37
        assert stored["entity_data"][f"{FREEZER}___"] == 0
        assert (
            stored["entity_descriptions"][f"{FRIDGE}___"]["native_unit_of_measurement"]
            == UnitOfTemperature.FAHRENHEIT
        )

        # The sensors are recreated from the stored data straight away, but
        # the appliance has not been heard yet.
        assert sensor_state(restarted, FRIDGE) == STATE_UNAVAILABLE
        assert sensor_state(restarted, FREEZER) == STATE_UNAVAILABLE

        # Only Power Cool frames arrive: the fridge temperature is the
        # restored one, not unknown.
        await inject_payload(restarted, FRIDGE_POWER_COOL)
        assert restarted_entry.runtime_data.appliance.temperature("fridge") is None
        assert sensor_state(restarted, FRIDGE) not in NO_READING
        assert native_fahrenheit(restarted, FRIDGE) == pytest.approx(37)
        assert native_fahrenheit(restarted, FREEZER) == pytest.approx(0)

        await inject_payload(restarted, FRIDGE_POWER_COOL_DOOR_OPEN)
        await inject_payload(restarted, FRIDGE_420C)
        await inject_payload(restarted, FRIDGE_POWER_COOL_FREEZER_MINUS_2F)
        assert native_fahrenheit(restarted, FRIDGE) == pytest.approx(37)
        assert native_fahrenheit(restarted, FREEZER) == pytest.approx(-2)

        # Power Cool ends with a new setpoint.
        await inject_payload(restarted, FRIDGE_SETPOINT_36F)
        assert native_fahrenheit(restarted, FRIDGE) == pytest.approx(36)
        assert native_fahrenheit(restarted, FREEZER) == pytest.approx(0)


async def test_restart_without_stored_temperature(hass: HomeAssistant) -> None:
    """A fridge first seen during Power Cool stays unknown across a restart."""
    entry = await setup_entry(hass)
    await inject_payload(hass, FRIDGE_POWER_COOL)
    assert sensor_state(hass, FRIDGE) == STATE_UNKNOWN

    async with async_restart_home_assistant(hass, entry, US_CUSTOMARY_SYSTEM) as (
        restarted,
        _,
    ):
        await inject_payload(restarted, FRIDGE_POWER_COOL)
        assert sensor_state(restarted, FRIDGE) == STATE_UNKNOWN
        assert native_fahrenheit(restarted, FREEZER) == pytest.approx(0)

        await inject_payload(restarted, FRIDGE_IDLE)
        assert native_fahrenheit(restarted, FRIDGE) == pytest.approx(37)


async def test_restored_sensor_is_converted_after_restart(hass: HomeAssistant) -> None:
    """After a restart the sensors still use the configured unit system."""
    entry = await setup_entry(hass)
    await inject_payload(hass, FRIDGE_IDLE)
    entity_id = get_entity_id(hass, FRIDGE)
    assert entity_id is not None
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.attributes[ATTR_UNIT_OF_MEASUREMENT] == UnitOfTemperature.CELSIUS

    async with async_restart_home_assistant(hass, entry, METRIC_SYSTEM) as (
        restarted,
        _,
    ):
        await inject_payload(restarted, FRIDGE_POWER_COOL)

        state = restarted.states.get(entity_id)
        assert state is not None
        assert state.attributes[ATTR_UNIT_OF_MEASUREMENT] == UnitOfTemperature.CELSIUS
        assert float(state.state) == pytest.approx(fahrenheit_to_celsius(37))


@pytest.mark.parametrize(
    "units",
    [
        pytest.param(US_CUSTOMARY_SYSTEM, id="us_customary"),
        pytest.param(METRIC_SYSTEM, id="metric"),
    ],
)
async def test_unit_switch_while_hidden_across_restart(
    hass: HomeAssistant, units: UnitSystem
) -> None:
    """A stored temperature keeps its unit when the panel unit changes meanwhile."""
    hass.config.units = units
    entry = await setup_entry(hass)
    await inject_payload(hass, FRIDGE_IDLE)
    await inject_payload(hass, FRIDGE_POWER_COOL)

    async with async_restart_home_assistant(hass, entry, units) as (
        restarted,
        restarted_entry,
    ):
        # Power Cool still hides the fridge; the panel now shows Celsius, so
        # the only unit in the frame is the freezer's.
        await inject_payload(restarted, FRIDGE_POWER_COOL_CELSIUS)
        assert restarted_entry.runtime_data.appliance.temperature("fridge") is None
        assert native_fahrenheit(restarted, FRIDGE) == pytest.approx(37)
        assert native_fahrenheit(restarted, FREEZER) == pytest.approx(
            celsius_to_fahrenheit(-18)
        )

        # What is stored now must still describe the fridge value correctly.
        async with async_restart_home_assistant(restarted, restarted_entry, units) as (
            restarted_again,
            _,
        ):
            await inject_payload(restarted_again, FRIDGE_POWER_COOL_CELSIUS)
            assert native_fahrenheit(restarted_again, FRIDGE) == pytest.approx(37)

            # Power Cool ends: the fridge is read again, in Celsius.
            await inject_payload(restarted_again, FRIDGE_CELSIUS)
            assert native_fahrenheit(restarted_again, FRIDGE) == pytest.approx(
                celsius_to_fahrenheit(3)
            )
            assert native_fahrenheit(restarted_again, FREEZER) == pytest.approx(
                celsius_to_fahrenheit(-18)
            )


@pytest.mark.usefixtures("us_customary_units")
async def test_unit_switch_while_hidden_across_reload(hass: HomeAssistant) -> None:
    """After a reload a restored temperature is never relabelled either."""
    entry = await setup_entry(hass)
    start = time.monotonic()
    await inject_payload(hass, FRIDGE_IDLE, monotonic_time=start)
    await inject_payload(hass, FRIDGE_POWER_COOL, monotonic_time=start)

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    await inject_payload(hass, FRIDGE_POWER_COOL_CELSIUS, monotonic_time=start)
    assert sensor_state(hass, FRIDGE) == "37"

    # Out of range and back in range writes every entity again.
    stale = start + FALLBACK_MAXIMUM_STALE_ADVERTISEMENT_SECONDS + 1
    with patch_bluetooth_time(stale):
        async_fire_time_changed(
            hass,
            dt_util.utcnow()
            + timedelta(seconds=FALLBACK_MAXIMUM_STALE_ADVERTISEMENT_SECONDS + 1),
        )
        await hass.async_block_till_done()
    assert sensor_state(hass, FRIDGE) == STATE_UNAVAILABLE
    await inject_payload(hass, FRIDGE_POWER_COOL_CELSIUS, monotonic_time=stale + 1)

    assert sensor_state(hass, FRIDGE) == "37"
    assert native_fahrenheit(hass, FREEZER) == pytest.approx(celsius_to_fahrenheit(-18))


# --- Identity frames, scan responses --------------------------------------------


@pytest.mark.usefixtures("us_customary_units")
@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(FRIDGE_420C, id="identity"),
        pytest.param(FRIDGE_420C_WITH_SCAN_RSP, id="identity+scan_rsp"),
        pytest.param(SCAN_RSP, id="scan_rsp"),
        pytest.param(FRIDGE_IDLE_WITH_SCAN_RSP, id="status+scan_rsp"),
    ],
)
async def test_other_frames_keep_temperatures(
    hass: HomeAssistant, payload: bytes
) -> None:
    """Frames without new status do not disturb the temperatures."""
    await setup_entry(hass)
    await inject_payload(hass, FRIDGE_SETPOINT_36F)
    await inject_payload(hass, FRIDGE_IDLE)

    await inject_payload(hass, payload)

    assert sensor_state(hass, FRIDGE) == "37"
    assert sensor_state(hass, FREEZER) == "0"


@pytest.mark.usefixtures("us_customary_units")
async def test_alternating_identity_and_status_bursts(
    hass: HomeAssistant, device_registry: dr.DeviceRegistry
) -> None:
    """Alternating 420c / 421f bursts keep the temperatures and add identity."""
    entry = await setup_entry(hass, title="Samsung Refrigerator", serial_tail=None)
    assert get_entity_id(hass, SETUP_ID) is None

    # Identity first: there is no status yet, so no temperature sensors.
    await inject_payload(hass, FRIDGE_420C)
    assert get_entity_id(hass, SETUP_ID) is not None
    assert get_entity_id(hass, WIFI_MAC) is not None
    assert get_entity_id(hass, FRIDGE) is None
    assert get_entity_id(hass, FREEZER) is None
    assert entry.data[CONF_SERIAL_TAIL] is None

    await inject_payload(hass, FRIDGE_IDLE)
    assert sensor_state(hass, FRIDGE) == "37"
    assert sensor_state(hass, FREEZER) == "0"

    for index, payload in enumerate(
        (
            FRIDGE_420C,
            FRIDGE_IDLE,
            FRIDGE_420C_WITH_SCAN_RSP,
            FRIDGE_IDLE_WITH_SCAN_RSP,
            SCAN_RSP,
            FRIDGE_IDLE,
            SCAN_RSP,
            FRIDGE_420C,
            SCAN_RSP,
            FRIDGE_420C_WITH_SCAN_RSP,
            FRIDGE_DOOR_OPEN_WITH_SCAN_RSP,
            FRIDGE_420C,
            FRIDGE_DOOR_OPEN,
            SCAN_RSP,
            FRIDGE_IDLE_WITH_SCAN_RSP,
            FRIDGE_420C,
        )
    ):
        await inject_payload(hass, payload)
        assert sensor_state(hass, FRIDGE) == "37", f"frame {index}"
        assert sensor_state(hass, FREEZER) == "0", f"frame {index}"

    # A setpoint change in the middle of the stream is still picked up.
    await inject_payload(hass, FRIDGE_SETPOINT_36F)
    await inject_payload(hass, FRIDGE_420C_WITH_SCAN_RSP)
    assert sensor_state(hass, FRIDGE) == "36"
    assert sensor_state(hass, FREEZER) == "0"

    # The scan response taught the serial number tail.
    assert entry.data[CONF_SERIAL_TAIL] == "7C4E"
    assert entry.data[CONF_DEVICE_TYPE] == 0x00
    assert entry.title == "Samsung Refrigerator (7C4E)"
    devices = dr.async_entries_for_config_entry(device_registry, entry.entry_id)
    assert len(devices) == 1
    assert devices[0].name == "Samsung Refrigerator (7C4E)"


@pytest.mark.usefixtures("us_customary_units", "entity_registry_enabled_by_default")
@pytest.mark.parametrize(
    ("payload", "raw", "serial_tail"),
    [
        pytest.param(FRIDGE_420C, None, None, id="identity"),
        pytest.param(FRIDGE_420C_WITH_SCAN_RSP, None, "7C4E", id="concatenated"),
        pytest.param(
            # Active scanners that report raw data: the scan response is the
            # only 0x0075 value left in manufacturer_data.
            SCAN_RSP,
            raw_advertisement(FRIDGE_420C, SCAN_RSP),
            "7C4E",
            id="raw_advertisement",
        ),
    ],
)
async def test_identity_frame_creates_diagnostics(
    hass: HomeAssistant, payload: bytes, raw: bytes | None, serial_tail: str | None
) -> None:
    """A 420c identity frame adds the setup id and hardware MAC sensors."""
    entry = await setup_entry(hass, title="Samsung Refrigerator", serial_tail=None)
    await inject_payload(hass, FRIDGE_IDLE)
    assert get_entity_id(hass, SETUP_ID) is None
    assert get_entity_id(hass, WIFI_MAC) is None

    await inject_payload(hass, payload, raw=raw)

    assert sensor_state(hass, SETUP_ID) == "RE06"
    assert sensor_state(hass, WIFI_MAC) == "AA:BB:CC:00:7C:4E"
    assert sensor_state(hass, FRIDGE) == "37"
    assert sensor_state(hass, FREEZER) == "0"
    assert entry.data[CONF_SERIAL_TAIL] == serial_tail


async def test_bare_scan_response_creates_no_identity_sensors(
    hass: HomeAssistant,
) -> None:
    """A lone scan response teaches the serial tail but no identity."""
    entry = await setup_entry(hass, title="Samsung Refrigerator", serial_tail=None)
    await inject_payload(hass, FRIDGE_IDLE)

    await inject_payload(hass, SCAN_RSP)

    assert entry.data[CONF_SERIAL_TAIL] == "7C4E"
    assert get_entity_id(hass, SETUP_ID) is None
    assert get_entity_id(hass, WIFI_MAC) is None


# --- FlexZone and vanishing compartments ----------------------------------------


@pytest.mark.usefixtures("us_customary_units")
async def test_flexzone_sensor_is_added_dynamically(hass: HomeAssistant) -> None:
    """A third compartment that shows up later gets its own sensor."""
    await setup_entry(hass)
    await inject_payload(hass, FRIDGE_IDLE)
    assert get_entity_id(hass, FLEXZONE) is None

    await inject_payload(hass, FRIDGE_FLEXZONE)

    entity_id = get_entity_id(hass, FLEXZONE)
    assert entity_id == "sensor.samsung_refrigerator_7c4e_flexzone_temperature"
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == "30"
    assert state.attributes[ATTR_UNIT_OF_MEASUREMENT] == UnitOfTemperature.FAHRENHEIT
    assert state.attributes[ATTR_DEVICE_CLASS] == SensorDeviceClass.TEMPERATURE
    assert state.attributes[ATTR_STATE_CLASS] == SensorStateClass.MEASUREMENT
    assert (
        state.attributes[ATTR_FRIENDLY_NAME]
        == "Samsung Refrigerator (7C4E) FlexZone temperature"
    )
    assert sensor_state(hass, FRIDGE) == "37"
    assert sensor_state(hass, FREEZER) == "0"


@pytest.mark.usefixtures("us_customary_units")
async def test_flexzone_rapid_mode_retains_temperature(hass: HomeAssistant) -> None:
    """A mode icon in the FlexZone slot keeps the FlexZone temperature."""
    await setup_entry(hass)
    await inject_payload(hass, FRIDGE_FLEXZONE)
    assert sensor_state(hass, FLEXZONE) == "30"

    await inject_payload(hass, FRIDGE_FLEXZONE_POWER)

    assert sensor_state(hass, FLEXZONE) == "30"
    assert sensor_state(hass, FRIDGE) == "37"
    assert sensor_state(hass, FREEZER) == "0"


async def test_unknown_zone_creates_no_sensor(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    """A temperature record for zone 3 or higher does not create an entity."""
    entry = await setup_entry(hass)
    await inject_payload(hass, FRIDGE_IDLE)
    before = {
        registry_entry.entity_id
        for registry_entry in er.async_entries_for_config_entry(
            entity_registry, entry.entry_id
        )
    }
    states_before = hass.states.async_entity_ids()

    await inject_payload(hass, FRIDGE_ZONE_3)

    after = {
        registry_entry.entity_id
        for registry_entry in er.async_entries_for_config_entry(
            entity_registry, entry.entry_id
        )
    }
    assert after == before
    assert hass.states.async_entity_ids() == states_before
    assert temperature(hass, FRIDGE) == pytest.approx(fahrenheit_to_celsius(37))
    assert temperature(hass, FREEZER) == pytest.approx(fahrenheit_to_celsius(0))


@pytest.mark.usefixtures("us_customary_units")
@pytest.mark.parametrize(
    ("first", "second", "expected"),
    [
        pytest.param(
            FRIDGE_FLEXZONE,
            FRIDGE_IDLE,
            {FRIDGE: "37", FREEZER: "0", FLEXZONE: STATE_UNKNOWN},
            id="flexzone",
        ),
        pytest.param(
            FRIDGE_IDLE,
            FRIDGE_ONLY_FREEZER,
            {FRIDGE: STATE_UNKNOWN, FREEZER: "0"},
            id="fridge",
        ),
        pytest.param(
            FRIDGE_IDLE,
            FRIDGE_ONLY_FRIDGE,
            {FRIDGE: "37", FREEZER: STATE_UNKNOWN},
            id="freezer",
        ),
        pytest.param(
            FRIDGE_IDLE,
            FRIDGE_NO_COMPARTMENT,
            {FRIDGE: STATE_UNKNOWN, FREEZER: STATE_UNKNOWN},
            id="all",
        ),
    ],
)
async def test_vanished_zone_becomes_unknown(
    hass: HomeAssistant, first: bytes, second: bytes, expected: dict[str, str]
) -> None:
    """A complete frame without mode icons drops a missing zone's reading."""
    await setup_entry(hass)
    await inject_payload(hass, first)

    await inject_payload(hass, second)

    for key, state in expected.items():
        assert sensor_state(hass, key) == state, key

    # The reading comes back as soon as the zone is broadcast again.
    await inject_payload(hass, first)
    for key in expected:
        assert sensor_state(hass, key) not in NO_READING, key


# --- Truncated and malformed frames ---------------------------------------------


@pytest.mark.usefixtures("us_customary_units")
@pytest.mark.parametrize(
    "length",
    [
        pytest.param(length) if length in (5, 10) else length
        for length in range(len(FRIDGE_IDLE))
    ],
)
async def test_truncated_frame_keeps_temperatures(
    hass: HomeAssistant, length: int
) -> None:
    """No prefix of a status frame blanks an existing temperature."""
    await setup_entry(hass)
    await inject_payload(hass, FRIDGE_IDLE)

    await inject_payload(hass, FRIDGE_IDLE[:length])

    assert sensor_state(hass, FRIDGE) == "37"
    assert sensor_state(hass, FREEZER) == "0"

    # The truncated frame did not wipe the remembered temperatures either:
    # Power Cool still has a fridge temperature to retain.
    await inject_payload(hass, FRIDGE_POWER_COOL)
    assert sensor_state(hass, FRIDGE) == "37"
    assert sensor_state(hass, FREEZER) == "0"

    # Decoding carries on with the next good frame.
    await inject_payload(hass, FRIDGE_SETPOINT_36F)
    assert sensor_state(hass, FRIDGE) == "36"
    assert sensor_state(hass, FREEZER) == "0"


@pytest.mark.usefixtures("us_customary_units")
@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(
            bytes.fromhex("421f0000020103014d2203400f"), id="tlv_length_overrun"
        ),
        pytest.param(bytes.fromhex("421f000004" + "0103"), id="record_header_only"),
        pytest.param(bytes.fromhex("421f000000" + "ff" * 19), id="zero_records"),
        pytest.param(bytes.fromhex("421f0000"), id="envelope_only"),
        pytest.param(bytes.fromhex("421f"), id="prefix_only"),
        pytest.param(bytes.fromhex("42"), id="one_byte"),
        pytest.param(bytes.fromhex("420c83075d"), id="truncated_identity"),
        pytest.param(bytes.fromhex("3233"), id="truncated_scan_response"),
        pytest.param(bytes.fromhex("ff" * 24), id="padding_only"),
        pytest.param(bytes.fromhex("00" * 24), id="zeros"),
        *UNRECOGNISED_STATUS_ARRAYS,
        *IMPOSSIBLE_LENGTH_STATUS_ARRAYS,
    ],
)
async def test_malformed_frame_keeps_temperatures(
    hass: HomeAssistant, payload: bytes
) -> None:
    """Malformed frames are ignored and never blank a temperature."""
    await setup_entry(hass)
    await inject_payload(hass, FRIDGE_IDLE)

    await inject_payload(hass, payload)

    assert sensor_state(hass, FRIDGE) == "37"
    assert sensor_state(hass, FREEZER) == "0"

    await inject_payload(hass, FRIDGE_SETPOINT_36F)
    assert sensor_state(hass, FRIDGE) == "36"


@pytest.mark.usefixtures("us_customary_units")
@pytest.mark.parametrize(
    "incomplete",
    [
        pytest.param(FRIDGE_IDLE[:10], id="cut-after-fridge-temperature"),
        pytest.param(FRIDGE_IDLE[:15], id="cut-after-freezer-temperature"),
        pytest.param(FRIDGE_IDLE[:18], id="cut-after-door-record"),
        pytest.param(
            bytes.fromhex("421f000002" + "0300" + "0103014d22" + "ff" * 12),
            id="door-length-0-then-fridge-temperature",
        ),
    ],
)
async def test_incomplete_first_frame_creates_no_temperature_sensor(
    hass: HomeAssistant, incomplete: bytes
) -> None:
    """Half a frame tells what the appliance is, but is not a reading."""
    entry = await setup_entry(
        hass, title="Samsung Appliance", device_type=None, serial_tail=None
    )

    await inject_payload(hass, incomplete)

    assert get_entity_id(hass, FRIDGE) is None
    assert get_entity_id(hass, FREEZER) is None
    assert entry.runtime_data.appliance.temperatures == {}
    # The header of the frame is enough to name the appliance.
    assert entry.title == "Samsung Refrigerator"
    assert dict(entry.data) == {CONF_DEVICE_TYPE: 0x00, CONF_SERIAL_TAIL: None}
    assert get_entity_id(hass, DEVICE_TYPE) is not None

    # Power Cool hides the fridge temperature: the one that half a frame
    # carried is not shown in its place.
    await inject_payload(hass, FRIDGE_POWER_COOL)
    assert sensor_state(hass, FRIDGE) == STATE_UNKNOWN
    assert sensor_state(hass, FREEZER) == "0"

    await inject_payload(hass, FRIDGE_IDLE)
    assert sensor_state(hass, FRIDGE) == "37"
    assert sensor_state(hass, FREEZER) == "0"


@pytest.mark.usefixtures("us_customary_units")
async def test_truncated_frame_during_power_cool(hass: HomeAssistant) -> None:
    """A truncated Power Cool frame keeps both temperatures."""
    await setup_entry(hass)
    await inject_payload(hass, FRIDGE_IDLE)
    await inject_payload(hass, FRIDGE_POWER_COOL)

    for length in (4, 6, 7, 9, 11, 12):
        await inject_payload(hass, FRIDGE_POWER_COOL[:length])
        assert sensor_state(hass, FRIDGE) == "37", length
        assert sensor_state(hass, FREEZER) == "0", length


# --- Diagnostic sensors ---------------------------------------------------------


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_diagnostic_sensors(hass: HomeAssistant) -> None:
    """The diagnostic sensors expose signal strength, type and identity."""
    await setup_entry(hass)
    await inject_payload(hass, FRIDGE_IDLE, rssi=-60)

    entity_id = get_entity_id(hass, SIGNAL_STRENGTH)
    assert entity_id == "sensor.samsung_refrigerator_7c4e_signal_strength"
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == "-60"
    assert (
        state.attributes[ATTR_UNIT_OF_MEASUREMENT] == SIGNAL_STRENGTH_DECIBELS_MILLIWATT
    )
    assert state.attributes[ATTR_DEVICE_CLASS] == SensorDeviceClass.SIGNAL_STRENGTH
    assert state.attributes[ATTR_STATE_CLASS] == SensorStateClass.MEASUREMENT

    entity_id = get_entity_id(hass, DEVICE_TYPE)
    assert entity_id == "sensor.samsung_refrigerator_7c4e_appliance_type"
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == "refrigerator"
    assert state.attributes[ATTR_DEVICE_CLASS] == SensorDeviceClass.ENUM
    assert "refrigerator" in state.attributes[ATTR_OPTIONS]
    assert "washer" in state.attributes[ATTR_OPTIONS]

    # Identity sensors need a 420c frame.
    assert get_entity_id(hass, SETUP_ID) is None
    assert get_entity_id(hass, WIFI_MAC) is None

    await inject_payload(hass, FRIDGE_420C, rssi=-72)

    entity_id = get_entity_id(hass, SETUP_ID)
    assert entity_id == "sensor.samsung_refrigerator_7c4e_setup_id"
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == "RE06"

    entity_id = get_entity_id(hass, WIFI_MAC)
    assert entity_id == "sensor.samsung_refrigerator_7c4e_hardware_mac_address"
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == "AA:BB:CC:00:7C:4E"

    assert sensor_state(hass, SIGNAL_STRENGTH) == "-72"
    assert sensor_state(hass, DEVICE_TYPE) == "refrigerator"


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_signal_strength_follows_rssi(hass: HomeAssistant) -> None:
    """The signal strength sensor follows every RSSI change of 5 dB or more."""
    await setup_entry(hass)

    for payload, rssi in (
        (FRIDGE_IDLE, -60),
        (FRIDGE_420C, -71),
        (FRIDGE_SETPOINT_36F, -48),
        (SCAN_RSP, -90),
        (FRIDGE_POWER_COOL, -55),
        (FRIDGE_IDLE[:6], -83),
    ):
        await inject_payload(hass, payload, rssi=rssi)
        assert sensor_state(hass, SIGNAL_STRENGTH) == str(rssi)


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
@pytest.mark.parametrize(
    ("readings", "written"),
    [
        pytest.param(
            [(0.2, -61), (0.4, -59), (0.6, -64), (0.8, -56), (59.5, -62)],
            [],
            id="jitter",
        ),
        pytest.param(
            [(0.2, -62), (0.4, -65), (0.6, -63), (0.8, -70), (1.0, -66), (1.2, -65)],
            ["-65", "-70", "-65"],
            id="steps_of_5_db",
        ),
        pytest.param(
            [(30.0, -61), (59.5, -62), (60.0, -62), (119.5, -61), (120.0, -61)],
            ["-62", "-61"],
            id="refresh_after_60_s",
        ),
    ],
)
async def test_signal_strength_is_rate_limited(
    hass: HomeAssistant, readings: list[tuple[float, int]], written: list[str]
) -> None:
    """A new signal strength needs a 5 dB move or a 60 s old published value."""
    await setup_entry(hass)
    # A whole number keeps the offsets below exact.
    start = float(int(time.monotonic()))
    await inject_payload(hass, FRIDGE_IDLE, rssi=-60, monotonic_time=start)
    entity_id = get_entity_id(hass, SIGNAL_STRENGTH)
    assert entity_id is not None
    assert sensor_state(hass, SIGNAL_STRENGTH) == "-60"
    seen: list[str] = []

    @callback
    def record_state(event: Event[EventStateChangedData]) -> None:
        new_state = event.data["new_state"]
        seen.append(STATE_UNAVAILABLE if new_state is None else new_state.state)

    unsubscribe = async_track_state_change_event(hass, [entity_id], record_state)
    for index, (elapsed, rssi) in enumerate(readings):
        # The appliance alternates between its two payloads, which is why
        # Home Assistant hands every one of them to the integration.
        await inject_payload(
            hass,
            FRIDGE_IDLE if index % 2 else FRIDGE_420C,
            rssi=rssi,
            monotonic_time=start + elapsed,
        )
    unsubscribe()

    assert seen == written


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_identity_before_status_diagnostics(hass: HomeAssistant) -> None:
    """Identity sensors do not need a status frame; the type sensor does."""
    await setup_entry(hass)

    await inject_payload(hass, FRIDGE_420C_WITH_SCAN_RSP, rssi=-64)

    assert sensor_state(hass, SETUP_ID) == "RE06"
    assert sensor_state(hass, WIFI_MAC) == "AA:BB:CC:00:7C:4E"
    assert sensor_state(hass, SIGNAL_STRENGTH) == "-64"
    assert get_entity_id(hass, DEVICE_TYPE) is None

    await inject_payload(hass, FRIDGE_IDLE, rssi=-64)
    assert sensor_state(hass, DEVICE_TYPE) == "refrigerator"


@pytest.mark.parametrize("key", DIAGNOSTIC_KEYS)
async def test_diagnostic_sensors_disabled_by_default(
    hass: HomeAssistant, entity_registry: er.EntityRegistry, key: str
) -> None:
    """Diagnostic sensors are registered, disabled and without a state."""
    await setup_entry(hass)
    await inject_payload(hass, FRIDGE_IDLE)
    await inject_payload(hass, FRIDGE_420C)

    entity_id = get_entity_id(hass, key)
    assert entity_id is not None
    registry_entry = entity_registry.async_get(entity_id)
    assert registry_entry is not None
    assert registry_entry.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert registry_entry.entity_category is EntityCategory.DIAGNOSTIC
    assert hass.states.get(entity_id) is None


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
@pytest.mark.parametrize("key", DIAGNOSTIC_KEYS)
async def test_diagnostic_sensors_category_when_enabled(
    hass: HomeAssistant, entity_registry: er.EntityRegistry, key: str
) -> None:
    """Enabled diagnostic sensors keep the diagnostic entity category."""
    await setup_entry(hass)
    await inject_payload(hass, FRIDGE_IDLE)
    await inject_payload(hass, FRIDGE_420C)

    entity_id = get_entity_id(hass, key)
    assert entity_id is not None
    registry_entry = entity_registry.async_get(entity_id)
    assert registry_entry is not None
    assert registry_entry.disabled_by is None
    assert registry_entry.entity_category is EntityCategory.DIAGNOSTIC
    assert hass.states.get(entity_id) is not None


# --- Availability ---------------------------------------------------------------


async def test_no_entities_before_first_advertisement(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    """Setting up the entry alone creates no sensors."""
    entry = await setup_entry(hass)

    assert entry.state is ConfigEntryState.LOADED
    assert not er.async_entries_for_config_entry(entity_registry, entry.entry_id)


@pytest.mark.usefixtures("us_customary_units", "entity_registry_enabled_by_default")
@pytest.mark.parametrize(
    ("returning", "expected"),
    [
        pytest.param(FRIDGE_IDLE, {FRIDGE: "37", FREEZER: "0"}, id="idle"),
        pytest.param(FRIDGE_POWER_COOL, {FRIDGE: "37", FREEZER: "0"}, id="power_cool"),
        pytest.param(
            FRIDGE_POWER_COOL_AND_FREEZE, {FRIDGE: "37", FREEZER: "0"}, id="both"
        ),
        pytest.param(FRIDGE_420C, {FRIDGE: "37", FREEZER: "0"}, id="identity"),
        pytest.param(FRIDGE_SETPOINT_36F, {FRIDGE: "36", FREEZER: "0"}, id="changed"),
    ],
)
async def test_unavailable_when_appliance_stops_advertising(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    returning: bytes,
    expected: dict[str, str],
) -> None:
    """All entities go unavailable and return with their temperatures."""
    entry = await setup_entry(hass)
    start = time.monotonic()
    inject_service_info(hass, make_service_info(FRIDGE_420C, monotonic_time=start))
    inject_service_info(hass, make_service_info(FRIDGE_IDLE, monotonic_time=start))
    await hass.async_block_till_done()

    entity_ids = [
        registry_entry.entity_id
        for registry_entry in er.async_entries_for_config_entry(
            entity_registry, entry.entry_id
        )
    ]
    sensor_ids = [
        get_entity_id(hass, key) for key in (FRIDGE, FREEZER, *DIAGNOSTIC_KEYS)
    ]
    assert None not in sensor_ids
    assert set(sensor_ids) <= set(entity_ids)
    for entity_id in entity_ids:
        state = hass.states.get(entity_id)
        assert state is not None, entity_id
        assert state.state not in NO_READING, entity_id

    # The periodic check runs, but the appliance is not stale yet.
    with patch_bluetooth_time(start + UNAVAILABLE_TRACK_SECONDS + 1):
        async_fire_time_changed(
            hass, dt_util.utcnow() + timedelta(seconds=UNAVAILABLE_TRACK_SECONDS + 1)
        )
        await hass.async_block_till_done()
    assert sensor_state(hass, FRIDGE) == "37"
    assert sensor_state(hass, FREEZER) == "0"

    # No advertisement for longer than the stale window.
    stale = start + FALLBACK_MAXIMUM_STALE_ADVERTISEMENT_SECONDS + 1
    with patch_bluetooth_time(stale):
        async_fire_time_changed(
            hass,
            dt_util.utcnow()
            + timedelta(seconds=FALLBACK_MAXIMUM_STALE_ADVERTISEMENT_SECONDS + 1),
        )
        await hass.async_block_till_done()
    for entity_id in entity_ids:
        state = hass.states.get(entity_id)
        assert state is not None, entity_id
        assert state.state == STATE_UNAVAILABLE, entity_id

    # The next advertisement brings everything back, temperatures intact.
    inject_service_info(hass, make_service_info(returning, monotonic_time=stale + 1))
    await hass.async_block_till_done()
    for entity_id in entity_ids:
        state = hass.states.get(entity_id)
        assert state is not None, entity_id
        assert state.state not in NO_READING, entity_id
    for key, state in expected.items():
        assert sensor_state(hass, key) == state, key
    assert sensor_state(hass, DEVICE_TYPE) == "refrigerator"
    assert sensor_state(hass, SETUP_ID) == "RE06"


@pytest.mark.usefixtures("us_customary_units")
async def test_unload_makes_sensors_unavailable(hass: HomeAssistant) -> None:
    """Unloading the entry leaves the sensors unavailable."""
    entry = await setup_entry(hass)
    await inject_payload(hass, FRIDGE_IDLE)
    assert sensor_state(hass, FRIDGE) == "37"

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert sensor_state(hass, FRIDGE) == STATE_UNAVAILABLE
    assert sensor_state(hass, FREEZER) == STATE_UNAVAILABLE


# --- Mapping of the appliance state to sensors ----------------------------------


@pytest.mark.parametrize(
    ("frames", "expected"),
    [
        pytest.param(
            (FRIDGE_IDLE, FRIDGE_POWER_COOL_CELSIUS),
            {
                FRIDGE: (37, UnitOfTemperature.FAHRENHEIT),
                FREEZER: (-18, UnitOfTemperature.CELSIUS),
            },
            id="hidden_fridge_keeps_fahrenheit",
        ),
        pytest.param(
            (FRIDGE_IDLE, FRIDGE_POWER_FREEZE, FRIDGE_POWER_FREEZE_CELSIUS),
            {
                FRIDGE: (3, UnitOfTemperature.CELSIUS),
                FREEZER: (0, UnitOfTemperature.FAHRENHEIT),
            },
            id="hidden_freezer_keeps_fahrenheit",
        ),
    ],
)
def test_unit_switch_during_rapid_mode_keeps_units_per_zone(
    frames: tuple[bytes, ...], expected: dict[str, tuple[int, UnitOfTemperature]]
) -> None:
    """A unit switch while a zone is hidden leaves each value with its own unit."""
    appliance = SamsungAppliance()
    for frame in frames:
        appliance.update(frame)

    descriptions, values = sensor_values(
        SamsungBleData(appliance=appliance, rssi=-60, device_info=DeviceInfo())
    )

    assert {
        key: (values[key], descriptions[key].native_unit_of_measurement)
        for key in expected
    } == expected


def test_compartment_without_reading_gets_fallback_unit() -> None:
    """A compartment never read is described with the unit of another one."""
    appliance = SamsungAppliance()
    appliance.update(FRIDGE_POWER_COOL_CELSIUS)

    descriptions, values = sensor_values(
        SamsungBleData(appliance=appliance, rssi=-60, device_info=DeviceInfo())
    )

    assert FRIDGE not in values
    assert descriptions[FRIDGE].native_unit_of_measurement == UnitOfTemperature.CELSIUS


def test_stored_description_of_unknown_sensor_is_kept() -> None:
    """A description stored by another version, for a key unknown here, is used as it is."""
    description = SensorEntityDescription(key="sensor_of_another_version")
    assert description.key not in SENSOR_DESCRIPTIONS
    assert _canonical_description(description) is description
