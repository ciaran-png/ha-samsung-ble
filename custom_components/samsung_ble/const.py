"""Constants for the Samsung Appliances BLE integration."""

from typing import Final

from .protocol import DaDeviceType

DOMAIN: Final = "samsung_ble"

MANUFACTURER: Final = "Samsung"

# Config entry data. Both values are learned from advertisements; they are
# stored so the device can be named and described before the first frame
# arrives after a restart.
CONF_DEVICE_TYPE: Final = "device_type"
CONF_SERIAL_TAIL: Final = "serial_tail"

# How long a config flow waits for a status frame, which tells it what kind of
# appliance it has found, before it shows its confirmation for the first
# time: after a discovery, and after an appliance was chosen in the picker.
# The appliance broadcasts status frames several times a second, but a scanner
# that drops repeated advertisements can go a while without reporting one: up
# to 17 seconds in the captures.
ADVERTISEMENT_WAIT_TIMEOUT: Final = 20
# How long it waits for one again each time its confirmation is shown for an
# appliance that still has none. Whoever opens the dialog sits through this
# wait, so it is shorter than the first one.
REOPEN_WAIT_TIMEOUT: Final = 3
# Once the appliance type is known, how much longer a config flow waits for
# the serial number tail. It is only sent in the scan response, which passive
# scanners never receive, so this must stay short.
SERIAL_TAIL_GRACE: Final = 3
# How long the manual setup step listens for advertisements before it lists
# the appliances it found.
USER_SCAN_WINDOW: Final = 3

# How long the optional ownership check waits for the user to operate the
# appliance. Long enough to walk to it, short enough that somebody else's
# appliance changing state in the same window stays unlikely.
VERIFY_TIMEOUT: Final = 90
# The check compares with the state the appliance reported last before the
# check began, provided that report is at most this many seconds old. An owner
# who operates the appliance before its next status frame is received then
# still passes, while a state from minutes or days ago is never compared with.
# A flow follows its appliance from the moment it found it, so the limit only
# has to cover the longest stretch a scanner goes without a status frame.
BASELINE_MAX_AGE: Final = 20

# The appliance alternates two payloads several times a second, so nearly every
# advertisement reaches the coordinator, each with a slightly different RSSI.
# The published signal strength is only replaced when it moved by at least
# this many dB, or when it is older than the refresh interval (seconds).
SIGNAL_STRENGTH_MIN_CHANGE: Final = 5
SIGNAL_STRENGTH_REFRESH_INTERVAL: Final = 60

# Compartments that get a temperature sensor: protocol zone name -> entity key.
TEMPERATURE_KEYS: Final[dict[str, str]] = {
    "fridge": "fridge_temperature",
    "freezer": "freezer_temperature",
    "flexzone": "flexzone_temperature",
}

DEFAULT_APPLIANCE_NAME: Final = "Appliance"

# User-facing appliance names, used for config entry titles and device models.
DEVICE_TYPE_NAMES: Final[dict[int, str]] = {
    DaDeviceType.REFRIGERATOR: "Refrigerator",
    DaDeviceType.CUBE_REFRIGERATOR: "Cube Refrigerator",
    DaDeviceType.KIMCHI_REFRIGERATOR: "Kimchi Refrigerator",
    DaDeviceType.WASHER: "Washer",
    DaDeviceType.COMPOSITE_DEVICE: "Washer Dryer Combo",
    DaDeviceType.DRYER: "Dryer",
    DaDeviceType.AIR_DRESSER: "AirDresser",
    DaDeviceType.SHOE_MANAGEMENT_DEVICE: "Shoe Care",
    DaDeviceType.MICROPLASTIC_FILTER: "Microplastic Filter",
    DaDeviceType.DISHWASHER: "Dishwasher",
    DaDeviceType.RANGE: "Range",
    DaDeviceType.OVEN: "Oven",
    DaDeviceType.MICROWAVE: "Microwave",
    DaDeviceType.COOK_TOP: "Cooktop",
    DaDeviceType.AIR_CONDITIONER: "Air Conditioner",
    DaDeviceType.SYSTEM_AIR_CONDITIONER: "System Air Conditioner",
    DaDeviceType.AIR_PURIFIER: "Air Purifier",
    DaDeviceType.AIR_PURIFY_HUMIDIFIER: "Air Purifier Humidifier",
    DaDeviceType.AIR_SENSOR: "Air Sensor",
    DaDeviceType.DEHUMIDIFIER: "Dehumidifier",
    DaDeviceType.HOOD: "Hood",
    DaDeviceType.ROBOT_VACUUM: "Robot Vacuum",
    DaDeviceType.WINE_CELLAR: "Wine Cellar",
    DaDeviceType.WATER_PURIFIER: "Water Purifier",
}


def appliance_name(device_type_id: int | None) -> str:
    """Return the user-facing appliance name for a ``DaDeviceType`` byte."""
    if device_type_id is None:
        return DEFAULT_APPLIANCE_NAME
    return DEVICE_TYPE_NAMES.get(device_type_id, DEFAULT_APPLIANCE_NAME)


def appliance_title(device_type_id: int | None, serial_tail: str | None) -> str:
    """Build a title such as ``Samsung Refrigerator (231A)``."""
    title = f"{MANUFACTURER} {appliance_name(device_type_id)}"
    if serial_tail:
        title = f"{title} ({serial_tail})"
    return title
