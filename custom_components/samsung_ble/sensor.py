"""Sensor platform for Samsung Appliances BLE."""

from dataclasses import replace
from typing import Any

from homeassistant.components.bluetooth.passive_update_processor import (
    PassiveBluetoothDataProcessor,
    PassiveBluetoothDataUpdate,
    PassiveBluetoothEntityKey,
    PassiveBluetoothProcessorEntity,
)
from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
    EntityCategory,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import TEMPERATURE_KEYS
from .coordinator import SamsungBleConfigEntry, SamsungBleData
from .protocol import (
    UNIT_CELSIUS,
    UNIT_FAHRENHEIT,
    DaDeviceType,
    ProductGroup,
    SamsungAppliance,
)
from .protocol.const import (
    CAVITY_TYPE_BYTES,
    COOKING_STATE_BYTES,
    LIVING_OP_STATUS,
    LIVING_PROGRESS_STATE,
    VACUUM_CHARGE_BYTES,
    VACUUM_RUN_BYTES,
)

# Advertisements are pushed to us; there is nothing to poll or throttle.
PARALLEL_UPDATES = 0

type SensorValue = str | int | None

KEY_SIGNAL_STRENGTH = "signal_strength"
KEY_SETUP_ID = "setup_id"
KEY_WIFI_MAC = "wifi_mac"
KEY_DEVICE_TYPE = "device_type"
KEY_OPERATION_STATUS = "operation_status"
KEY_PROGRESS = "progress"
KEY_REMAINING_TIME = "remaining_time"
KEY_CYCLE_PHASE = "cycle_phase"
KEY_COOKING_STATE = "cooking_state"
KEY_CAVITY_TYPE = "cavity_type"
KEY_VACUUM_STATE = "vacuum_state"
KEY_CHARGING_STATE = "charging_state"

TEMPERATURE_UNITS: dict[str, UnitOfTemperature] = {
    UNIT_FAHRENHEIT: UnitOfTemperature.FAHRENHEIT,
    UNIT_CELSIUS: UnitOfTemperature.CELSIUS,
}

DEVICE_TYPE_OPTIONS = [device_type.name.lower() for device_type in DaDeviceType]

SENSOR_DESCRIPTIONS: dict[str, SensorEntityDescription] = {
    description.key: description
    for description in (
        *(
            SensorEntityDescription(
                key=key,
                translation_key=key,
                device_class=SensorDeviceClass.TEMPERATURE,
                state_class=SensorStateClass.MEASUREMENT,
                suggested_display_precision=0,
            )
            for key in TEMPERATURE_KEYS.values()
        ),
        SensorEntityDescription(
            key=KEY_OPERATION_STATUS,
            translation_key=KEY_OPERATION_STATUS,
            device_class=SensorDeviceClass.ENUM,
            options=list(LIVING_OP_STATUS.values()),
        ),
        SensorEntityDescription(
            key=KEY_PROGRESS,
            translation_key=KEY_PROGRESS,
            native_unit_of_measurement=PERCENTAGE,
            state_class=SensorStateClass.MEASUREMENT,
        ),
        SensorEntityDescription(
            key=KEY_REMAINING_TIME,
            translation_key=KEY_REMAINING_TIME,
            device_class=SensorDeviceClass.DURATION,
            native_unit_of_measurement=UnitOfTime.MINUTES,
        ),
        SensorEntityDescription(
            key=KEY_CYCLE_PHASE,
            translation_key=KEY_CYCLE_PHASE,
            device_class=SensorDeviceClass.ENUM,
            options=list(LIVING_PROGRESS_STATE.values()),
        ),
        SensorEntityDescription(
            key=KEY_COOKING_STATE,
            translation_key=KEY_COOKING_STATE,
            device_class=SensorDeviceClass.ENUM,
            options=list(COOKING_STATE_BYTES.values()),
        ),
        SensorEntityDescription(
            key=KEY_CAVITY_TYPE,
            translation_key=KEY_CAVITY_TYPE,
            device_class=SensorDeviceClass.ENUM,
            options=list(CAVITY_TYPE_BYTES.values()),
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
        SensorEntityDescription(
            key=KEY_VACUUM_STATE,
            translation_key=KEY_VACUUM_STATE,
            device_class=SensorDeviceClass.ENUM,
            options=list(VACUUM_RUN_BYTES.values()),
        ),
        SensorEntityDescription(
            key=KEY_CHARGING_STATE,
            translation_key=KEY_CHARGING_STATE,
            device_class=SensorDeviceClass.ENUM,
            options=list(VACUUM_CHARGE_BYTES.values()),
        ),
        SensorEntityDescription(
            key=KEY_SIGNAL_STRENGTH,
            device_class=SensorDeviceClass.SIGNAL_STRENGTH,
            native_unit_of_measurement=SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
            state_class=SensorStateClass.MEASUREMENT,
            entity_category=EntityCategory.DIAGNOSTIC,
            entity_registry_enabled_default=False,
        ),
        SensorEntityDescription(
            key=KEY_SETUP_ID,
            translation_key=KEY_SETUP_ID,
            entity_category=EntityCategory.DIAGNOSTIC,
            entity_registry_enabled_default=False,
        ),
        SensorEntityDescription(
            key=KEY_WIFI_MAC,
            translation_key=KEY_WIFI_MAC,
            entity_category=EntityCategory.DIAGNOSTIC,
            entity_registry_enabled_default=False,
        ),
        SensorEntityDescription(
            key=KEY_DEVICE_TYPE,
            translation_key=KEY_DEVICE_TYPE,
            device_class=SensorDeviceClass.ENUM,
            options=DEVICE_TYPE_OPTIONS,
            entity_category=EntityCategory.DIAGNOSTIC,
            entity_registry_enabled_default=False,
        ),
    )
}

LAUNDRY_GROUPS = (ProductGroup.LIVING, ProductGroup.COMPOSITE)
COOKING_GROUPS = (ProductGroup.OVEN, ProductGroup.MICROWAVE, ProductGroup.COOKTOP)


def _temperature_unit(appliance: SamsungAppliance) -> UnitOfTemperature | None:
    """Return the fallback unit for a compartment that has no reading."""
    for temperature in appliance.temperatures.values():
        if temperature is not None:
            return TEMPERATURE_UNITS[temperature.unit]
    return None


def _device_type_state(appliance: SamsungAppliance) -> str | None:
    """Return the appliance type as an enum state, if it is a known type."""
    name = (appliance.device_type_name or "").lower()
    return name if name in DEVICE_TYPE_OPTIONS else None


def sensor_values(
    data: SamsungBleData,
) -> tuple[dict[str, SensorEntityDescription], dict[str, SensorValue]]:
    """Map the appliance state to sensor descriptions and values.

    A key that has a description but no value keeps whatever value Home
    Assistant last stored for it. That is deliberate: it is how a temperature
    survives a restart that happens while Power Cool hides it.
    """
    appliance = data.appliance
    descriptions: dict[str, SensorEntityDescription] = {
        KEY_SIGNAL_STRENGTH: SENSOR_DESCRIPTIONS[KEY_SIGNAL_STRENGTH]
    }
    values: dict[str, SensorValue] = {KEY_SIGNAL_STRENGTH: data.rssi}

    def add(key: str, value: SensorValue) -> None:
        descriptions[key] = SENSOR_DESCRIPTIONS[key]
        values[key] = value

    if appliance.identity is not None:
        add(KEY_SETUP_ID, appliance.setup_id)
        add(KEY_WIFI_MAC, appliance.wifi_mac)

    if appliance.status is None:
        return descriptions, values

    add(KEY_DEVICE_TYPE, _device_type_state(appliance))
    group = appliance.product_group

    if group is ProductGroup.REFRIGERATOR:
        # A compartment is published in the unit of its own reading: the
        # remembered temperature of a compartment hidden by Power Cool can be
        # in another unit than the one the panel was switched to since. A
        # compartment without a reading needs the unit of another one before
        # its sensor can be described.
        fallback_unit = _temperature_unit(appliance)
        for zone in appliance.zones:
            if (key := TEMPERATURE_KEYS.get(zone)) is None:
                continue
            temperature = appliance.temperatures.get(zone)
            unit = (
                fallback_unit
                if temperature is None
                else TEMPERATURE_UNITS[temperature.unit]
            )
            if unit is not None:
                descriptions[key] = replace(
                    SENSOR_DESCRIPTIONS[key], native_unit_of_measurement=unit
                )
            if zone in appliance.temperatures:
                values[key] = None if temperature is None else temperature.value
    elif group in LAUNDRY_GROUPS:
        add(KEY_OPERATION_STATUS, appliance.operation_status)
        add(KEY_REMAINING_TIME, appliance.remaining_minutes)
        if appliance.has_extended_fields:
            add(KEY_PROGRESS, appliance.progress_pct)
            add(KEY_CYCLE_PHASE, appliance.progress_state)
    elif group in COOKING_GROUPS:
        add(KEY_COOKING_STATE, appliance.cooking_state)
        if group is ProductGroup.OVEN and (appliance.version or 0) >= 1:
            add(KEY_CAVITY_TYPE, appliance.cavity_type)
    elif group is ProductGroup.ROBOT_VACUUM:
        add(KEY_VACUUM_STATE, appliance.vacuum_state)
        add(KEY_CHARGING_STATE, appliance.vacuum_charge_state)

    return descriptions, values


def sensor_update(data: SamsungBleData) -> PassiveBluetoothDataUpdate[SensorValue]:
    """Convert the appliance state to a passive Bluetooth sensor update."""
    descriptions, values = sensor_values(data)
    return PassiveBluetoothDataUpdate(
        devices={None: data.device_info},
        entity_descriptions={
            PassiveBluetoothEntityKey(key, None): description
            for key, description in descriptions.items()
        },
        entity_data={
            PassiveBluetoothEntityKey(key, None): value for key, value in values.items()
        },
        entity_names={},
    )


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SamsungBleConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the sensors of a Samsung appliance."""
    coordinator = entry.runtime_data

    def update_method(data: SamsungBleData) -> PassiveBluetoothDataUpdate[SensorValue]:
        """Convert the appliance state, keeping the unit of values not read yet."""
        update = sensor_update(data)
        # A description that comes without a value belongs to a compartment
        # that was not read since startup, and only carries the unit of
        # another compartment. The value Home Assistant holds for it was
        # stored with the description the processor already has; replacing
        # that would relabel the stored number with a unit it was not read in.
        held = processor.entity_descriptions
        update.entity_descriptions = {
            key: description
            for key, description in update.entity_descriptions.items()
            if key in update.entity_data or key not in held
        }
        return update

    processor: PassiveBluetoothDataProcessor[SensorValue, SamsungBleData] = (
        PassiveBluetoothDataProcessor(update_method)
    )
    entry.async_on_unload(
        processor.async_add_entities_listener(SamsungBleSensor, async_add_entities)
    )
    entry.async_on_unload(
        coordinator.async_register_processor(processor, SensorEntityDescription)
    )


def _canonical_description(
    description: SensorEntityDescription,
) -> SensorEntityDescription:
    """Return the built-in description for a key, keeping the reported unit.

    Descriptions restored after a restart have their enums flattened to
    strings, which silently disables Home Assistant's temperature conversion.
    """
    if (canonical := SENSOR_DESCRIPTIONS.get(description.key)) is None:
        return description
    return replace(
        canonical,
        native_unit_of_measurement=description.native_unit_of_measurement,
    )


class SamsungBleSensor(
    PassiveBluetoothProcessorEntity[
        PassiveBluetoothDataProcessor[SensorValue, SamsungBleData]
    ],
    SensorEntity,
):
    """A sensor decoded from a Samsung appliance advertisement."""

    entity_description: SensorEntityDescription

    def __init__(
        self,
        processor: PassiveBluetoothDataProcessor[SensorValue, SamsungBleData],
        entity_key: PassiveBluetoothEntityKey,
        description: SensorEntityDescription,
        context: Any = None,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(processor, entity_key, description, context)
        self.entity_description = _canonical_description(description)

    @property
    def native_unit_of_measurement(self) -> str | None:
        """Return the unit the appliance reports this value in.

        Not cached: a refrigerator can be switched between Fahrenheit and
        Celsius on its panel at any time.
        """
        return self.entity_description.native_unit_of_measurement

    @property
    def suggested_display_precision(self) -> int | None:
        """Return one decimal for a temperature that Home Assistant converts."""
        # The appliance reports whole degrees. Converted to the other unit,
        # neighbouring setpoints would round to the same whole number.
        if (
            self.entity_description.key in TEMPERATURE_KEYS.values()
            and (native_unit := self.native_unit_of_measurement) is not None
            and self.unit_of_measurement != native_unit
        ):
            return 1
        return self.entity_description.suggested_display_precision

    @property
    def native_value(self) -> SensorValue:
        """Return the current value."""
        return self.processor.entity_data.get(self.entity_key)

    @callback
    def _handle_processor_update(
        self, new_data: PassiveBluetoothDataUpdate[SensorValue] | None
    ) -> None:
        """Pick up a changed description (temperature unit) before writing."""
        previous_unit = self.native_unit_of_measurement
        description = self.processor.entity_descriptions.get(self.entity_key)
        if description is not None:
            self.entity_description = _canonical_description(description)
        super()._handle_processor_update(new_data)
        if self.registry_entry and previous_unit != self.native_unit_of_measurement:
            # The display precision depends on whether Home Assistant converts
            # the native unit, and the sensor platform only stores it when the
            # entity is added or its registry entry changes. Without this a
            # panel switched from Celsius to Fahrenheit would keep showing
            # whole degrees, 36 / 37 / 38 F as 2 / 3 / 3 C.
            #
            # The method is private to the sensor platform. This runs inside
            # the Bluetooth callback, where an error would keep the entities
            # after this one from being written, so a Home Assistant without
            # the method must only cost the precision.
            update_precision = getattr(self, "_update_suggested_precision", None)
            if callable(update_precision):
                update_precision()
