"""Binary sensor platform for Samsung Appliances BLE."""

from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.components.bluetooth.passive_update_processor import (
    PassiveBluetoothDataProcessor,
    PassiveBluetoothDataUpdate,
    PassiveBluetoothEntityKey,
    PassiveBluetoothProcessorEntity,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import SamsungBleConfigEntry, SamsungBleData
from .protocol import ProductGroup

# Advertisements are pushed to us; there is nothing to poll or throttle.
PARALLEL_UPDATES = 0

KEY_DOOR = "door"
KEY_POWER_COOL = "power_cool"
KEY_POWER_FREEZE = "power_freeze"
KEY_QUICK_CONTROL_ALERT = "quick_control_alert"
KEY_POWER = "power"
KEY_SMART_CONTROL = "smart_control"
KEY_COOKING = "cooking"
KEY_SMARTTHINGS_ONBOARDED = "smartthings_onboarded"

BINARY_SENSOR_DESCRIPTIONS: dict[str, BinarySensorEntityDescription] = {
    description.key: description
    for description in (
        BinarySensorEntityDescription(
            key=KEY_DOOR,
            device_class=BinarySensorDeviceClass.DOOR,
        ),
        BinarySensorEntityDescription(
            key=KEY_POWER_COOL,
            translation_key=KEY_POWER_COOL,
            device_class=BinarySensorDeviceClass.RUNNING,
        ),
        BinarySensorEntityDescription(
            key=KEY_POWER_FREEZE,
            translation_key=KEY_POWER_FREEZE,
            device_class=BinarySensorDeviceClass.RUNNING,
        ),
        BinarySensorEntityDescription(
            key=KEY_QUICK_CONTROL_ALERT,
            translation_key=KEY_QUICK_CONTROL_ALERT,
            entity_category=EntityCategory.DIAGNOSTIC,
            entity_registry_enabled_default=False,
        ),
        BinarySensorEntityDescription(
            key=KEY_POWER,
            device_class=BinarySensorDeviceClass.POWER,
        ),
        BinarySensorEntityDescription(
            key=KEY_SMART_CONTROL,
            translation_key=KEY_SMART_CONTROL,
        ),
        BinarySensorEntityDescription(
            key=KEY_COOKING,
            translation_key=KEY_COOKING,
            device_class=BinarySensorDeviceClass.HEAT,
        ),
        BinarySensorEntityDescription(
            key=KEY_SMARTTHINGS_ONBOARDED,
            translation_key=KEY_SMARTTHINGS_ONBOARDED,
            entity_category=EntityCategory.DIAGNOSTIC,
            entity_registry_enabled_default=False,
        ),
    )
}

LAUNDRY_GROUPS = (ProductGroup.LIVING, ProductGroup.COMPOSITE)
COOKING_GROUPS = (ProductGroup.OVEN, ProductGroup.MICROWAVE, ProductGroup.COOKTOP)


def binary_sensor_values(data: SamsungBleData) -> dict[str, bool | None]:
    """Map the appliance state to binary sensor values.

    Only entities that make sense for the detected appliance are returned: the
    refrigerator ones depend on which compartments and records the appliance
    actually broadcasts.
    """
    appliance = data.appliance
    values: dict[str, bool | None] = {}

    if appliance.identity is not None:
        values[KEY_SMARTTHINGS_ONBOARDED] = appliance.owned

    if appliance.status is None:
        return values
    group = appliance.product_group

    if group is ProductGroup.REFRIGERATOR:
        if appliance.has_door:
            values[KEY_DOOR] = appliance.door_open
        if "fridge" in appliance.zones:
            values[KEY_POWER_COOL] = appliance.power_cool
        if "freezer" in appliance.zones:
            values[KEY_POWER_FREEZE] = appliance.power_freeze
        if appliance.has_quick_control_alert:
            values[KEY_QUICK_CONTROL_ALERT] = appliance.quick_control_alert
    elif group in LAUNDRY_GROUPS:
        values[KEY_SMART_CONTROL] = appliance.smart_control_enabled
        if appliance.has_extended_fields:
            values[KEY_POWER] = appliance.power_on
    elif group in COOKING_GROUPS:
        values[KEY_COOKING] = appliance.cooking
        if group is ProductGroup.COOKTOP:
            values[KEY_SMART_CONTROL] = appliance.smart_control_enabled
    elif group is ProductGroup.AIR:
        values[KEY_POWER] = appliance.power_on

    return values


def binary_sensor_update(
    data: SamsungBleData,
) -> PassiveBluetoothDataUpdate[bool | None]:
    """Convert the appliance state to a passive Bluetooth binary sensor update."""
    values = binary_sensor_values(data)
    return PassiveBluetoothDataUpdate(
        devices={None: data.device_info},
        entity_descriptions={
            PassiveBluetoothEntityKey(key, None): BINARY_SENSOR_DESCRIPTIONS[key]
            for key in values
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
    """Set up the binary sensors of a Samsung appliance."""
    coordinator = entry.runtime_data
    processor = PassiveBluetoothDataProcessor(binary_sensor_update)
    entry.async_on_unload(
        processor.async_add_entities_listener(
            SamsungBleBinarySensor, async_add_entities
        )
    )
    entry.async_on_unload(
        coordinator.async_register_processor(processor, BinarySensorEntityDescription)
    )


class SamsungBleBinarySensor(
    PassiveBluetoothProcessorEntity[
        PassiveBluetoothDataProcessor[bool | None, SamsungBleData]
    ],
    BinarySensorEntity,
):
    """A binary sensor decoded from a Samsung appliance advertisement."""

    def __init__(
        self,
        processor: PassiveBluetoothDataProcessor[bool | None, SamsungBleData],
        entity_key: PassiveBluetoothEntityKey,
        description: BinarySensorEntityDescription,
        context: Any = None,
    ) -> None:
        """Initialize the binary sensor."""
        super().__init__(processor, entity_key, description, context)
        # Descriptions restored after a restart have their enums flattened to
        # strings; use the built-in one.
        self.entity_description = BINARY_SENSOR_DESCRIPTIONS.get(
            description.key, description
        )

    @property
    def is_on(self) -> bool | None:
        """Return True if the binary sensor is on."""
        return self.processor.entity_data.get(self.entity_key)
