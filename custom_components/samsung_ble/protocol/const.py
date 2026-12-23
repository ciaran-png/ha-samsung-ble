"""Wire constants for Samsung Digital Appliance passive BLE advertisements.

Everything here describes cleartext manufacturer data broadcast under the
Bluetooth SIG company identifier ``0x0075`` (Samsung Electronics).

Provenance of each table is noted, because only part of it is verified on
hardware:

* **hardware-verified** - observed on a Samsung ``RF25C5551SR/AA`` refrigerator
  (HackRF channel 37 + CoreBluetooth captures, see ``tests/fixtures``).
* **table-derived** - taken from the wire tables in Samsung's SmartThings
  appliance plugin (``BleDaConst`` / ``BleParserForDaDevice``) and not yet
  confirmed against a real appliance of that type.
"""

from enum import IntEnum, StrEnum
from typing import Final

SAMSUNG_COMPANY_ID: Final = 0x0075

# "Manufacturer Specific Data" AD type, used when walking raw advertising data.
AD_TYPE_MANUFACTURER_DATA: Final = 0xFF

PACKET_PREFIX_OCF_IDENTITY: Final = b"\x42\x0c"
PACKET_PREFIX_DQC_STATUS: Final = b"\x42\x1f"

# Length of the primary (ADV_IND) manufacturer payload. The appliance pads the
# payload with 0xFF to exactly this size; anything after it is scan-response
# data that the host Bluetooth stack concatenated onto the same company id.
PRIMARY_PAYLOAD_LEN: Final = 24
# Length of the scan-response manufacturer payload ("231A" + 4 capability bytes).
SCAN_RESPONSE_PAYLOAD_LEN: Final = 8
SERIAL_TAIL_LEN: Final = 4

# OCF manufacturer id broadcast by Samsung Digital Appliances (hardware-verified).
MN_ID_DIGITAL_APPLIANCES: Final = "0AJT"


class DaDeviceType(IntEnum):
    """``DaDeviceType`` byte at offset 2 of a 0x421F frame (table-derived)."""

    REFRIGERATOR = 0x00  # hardware-verified
    CUBE_REFRIGERATOR = 0x09
    KIMCHI_REFRIGERATOR = 0x10
    WASHER = 0x20
    COMPOSITE_DEVICE = 0x28
    DRYER = 0x30
    AIR_DRESSER = 0x38
    SHOE_MANAGEMENT_DEVICE = 0x39
    MICROPLASTIC_FILTER = 0x3A
    DISHWASHER = 0x40
    RANGE = 0x50
    OVEN = 0x51
    MICROWAVE = 0x52
    COOK_TOP = 0x53
    AIR_CONDITIONER = 0x60
    SYSTEM_AIR_CONDITIONER = 0x61
    AIR_PURIFIER = 0x70
    AIR_PURIFY_HUMIDIFIER = 0x71
    AIR_SENSOR = 0x75
    DEHUMIDIFIER = 0x77
    HOOD = 0x78
    ROBOT_VACUUM = 0x80
    WINE_CELLAR = 0x81
    WATER_PURIFIER = 0x90


class ProductGroup(StrEnum):
    """Schema family used to decode the status bytes of a 0x421F frame."""

    REFRIGERATOR = "refrigerator"  # TLV schema
    LIVING = "living"  # washer, dryer, dishwasher, AirDresser
    COMPOSITE = "composite"  # washer + dryer combo / tower
    OVEN = "oven"  # oven, range
    MICROWAVE = "microwave"
    COOKTOP = "cooktop"
    AIR = "air"  # air conditioner, purifier, humidifier, dehumidifier
    ROBOT_VACUUM = "robot_vacuum"
    OTHER = "other"  # recognised frame, status layout not known


DEVICE_TYPE_TO_GROUP: Final[dict[int, ProductGroup]] = {
    DaDeviceType.REFRIGERATOR: ProductGroup.REFRIGERATOR,
    DaDeviceType.CUBE_REFRIGERATOR: ProductGroup.REFRIGERATOR,
    DaDeviceType.KIMCHI_REFRIGERATOR: ProductGroup.REFRIGERATOR,
    DaDeviceType.WINE_CELLAR: ProductGroup.REFRIGERATOR,
    DaDeviceType.WASHER: ProductGroup.LIVING,
    DaDeviceType.DRYER: ProductGroup.LIVING,
    DaDeviceType.AIR_DRESSER: ProductGroup.LIVING,
    DaDeviceType.DISHWASHER: ProductGroup.LIVING,
    DaDeviceType.COMPOSITE_DEVICE: ProductGroup.COMPOSITE,
    DaDeviceType.RANGE: ProductGroup.OVEN,
    DaDeviceType.OVEN: ProductGroup.OVEN,
    DaDeviceType.MICROWAVE: ProductGroup.MICROWAVE,
    DaDeviceType.COOK_TOP: ProductGroup.COOKTOP,
    DaDeviceType.AIR_CONDITIONER: ProductGroup.AIR,
    DaDeviceType.SYSTEM_AIR_CONDITIONER: ProductGroup.AIR,
    DaDeviceType.AIR_PURIFIER: ProductGroup.AIR,
    DaDeviceType.AIR_PURIFY_HUMIDIFIER: ProductGroup.AIR,
    DaDeviceType.DEHUMIDIFIER: ProductGroup.AIR,
    DaDeviceType.ROBOT_VACUUM: ProductGroup.ROBOT_VACUUM,
}

# --- Refrigerator TLV schema (hardware-verified on RF25C5551SR/AA) -----------

REF_TAG_TEMP_WITH_ICON: Final = 0x01
REF_TAG_MODE_ICON: Final = 0x02
REF_TAG_DOOR_STATUS: Final = 0x03
REF_TAG_QC_NOTIFICATION: Final = 0x04

TLV_PADDING: Final = 0xFF

REF_ZONE_FREEZER: Final = 0x00
REF_ZONE_FRIDGE: Final = 0x01
REF_ZONE_FLEXZONE: Final = 0x02

# Zone ids share a nibble with the mode icon (``0xD0 | zone``).
REF_ZONE_MAX: Final = 0x0F

REF_COMPARTMENT_NAMES: Final[dict[int, str]] = {
    REF_ZONE_FREEZER: "freezer",
    REF_ZONE_FRIDGE: "fridge",
    REF_ZONE_FLEXZONE: "flexzone",
}

# Tag 0x02 mode icons are ``0xD0 | zone``: the icon takes over the TLV slot of
# that zone's temperature while rapid cooling runs.
REF_MODE_ICON_BASE: Final = 0xD0
REF_MODE_ICON_ZONE_MASK: Final = 0x0F
REF_MODE_ICON_POWER_FREEZE: Final = REF_MODE_ICON_BASE | REF_ZONE_FREEZER  # 0xD0
REF_MODE_ICON_POWER_COOL: Final = REF_MODE_ICON_BASE | REF_ZONE_FRIDGE  # 0xD1

# Temperature encoding: temperature = raw_u8 - 40, in the unit given by the
# unit byte.
TEMP_OFFSET: Final = 40
TEMP_UNIT_CELSIUS: Final = 0x12
TEMP_UNIT_FAHRENHEIT: Final = 0x22
TEMP_RAW_INVALID: Final = 0xFF

# The RF25C5551SR/AA firmware sends 0x0F for open and 0xF0 for closed. The
# plugin table additionally lists 0x05 as "closed".
DOOR_OPEN_BYTES: Final = frozenset({0x0F})
DOOR_CLOSED_BYTES: Final = frozenset({0xF0, 0x05})

QC_ALERT_SHOW_BYTES: Final = frozenset({0x0F, 0x05})
QC_ALERT_HIDE_BYTES: Final = frozenset({0xF0})

# --- Positional schemas (table-derived) ---------------------------------------

LIVING_OP_STATUS: Final[dict[int, str]] = {
    0x00: "ready",
    0x05: "paused",
    0x0F: "running",
}

# 0xFF ("unknown" in the plugin table) is deliberately absent: it decodes to
# ``None`` so it is never confused with a real cycle phase.
LIVING_PROGRESS_STATE: Final[dict[int, str]] = {
    0x00: "none",
    0x10: "delay_wash",
    0xC2: "finished",
}

LIVING_MAX_HOURS: Final = 24
LIVING_MAX_MINUTES: Final = 59
PROGRESS_MAX_PCT: Final = 100

SMART_CONTROL_ENABLED: Final = 0x0F
SMART_CONTROL_DISABLED: Final = 0xF0

# Power is encoded per family; the tables are kept apart on purpose because
# values such as 0x05 mean different things in different fields.
LIVING_POWER_ON_BYTES: Final = frozenset({0x0F, 0x1F})
LIVING_POWER_OFF_BYTES: Final = frozenset({0x05, 0xF1})
AIR_POWER_ON_BYTES: Final = frozenset({0x81})
AIR_POWER_OFF_BYTES: Final = frozenset({0x80})

COOKING_STATE_BYTES: Final[dict[int, str]] = {
    0x01: "standby",
    0x02: "cooking",
}

CAVITY_TYPE_BYTES: Final[dict[int, str]] = {
    0x01: "single_cavity",
    0x02: "multi_cavity",
}

VACUUM_RUN_BYTES: Final[dict[int, str]] = {
    0x81: "cleaning_available",  # SHOW_START
    0x80: "cleaning_active",  # SHOW_STOP
    0x01: "start_disabled",  # DIM_START
    0x00: "stop_disabled",  # DIM_STOP
}

VACUUM_CHARGE_BYTES: Final[dict[int, str]] = {
    0x80: "return_to_charge_available",  # SHOW_CHARGE
    0x00: "charging_or_docked",  # DIM_CHARGE
}
