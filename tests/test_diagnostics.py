"""Test the Samsung Appliances BLE diagnostics."""

import json
from typing import Any

import pytest

from custom_components.samsung_ble.const import (
    CONF_DEVICE_TYPE,
    CONF_SERIAL_TAIL,
    DOMAIN,
)
from custom_components.samsung_ble.diagnostics import REDACTED_BYTE
from homeassistant.components import bluetooth
from homeassistant.components.diagnostics import REDACTED
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from . import (
    FRIDGE_420C,
    FRIDGE_420C_WITH_SCAN_RSP,
    FRIDGE_ADDRESS,
    FRIDGE_DOOR_OPEN,
    FRIDGE_IDLE,
    FRIDGE_IDLE_WITH_SCAN_RSP,
    FRIDGE_OTHER_LAYOUT,
    FRIDGE_OTHER_LAYOUT_LATER,
    FRIDGE_POWER_COOL,
    IMPOSSIBLE_LENGTH_STATUS_ARRAYS,
    SCAN_RSP,
    UNRECOGNISED_STATUS_ARRAYS,
    WASHER_RUNNING,
)
from .common import inject_service_info, make_service_info
from .helpers import (
    ClientSessionGenerator,
    MockConfigEntry,
    get_diagnostics_for_config_entry,
)

WASHER_ADDRESS = "AA:BB:CC:DD:EE:01"
SERIAL_TAIL = "231A"
DEFAULT_TITLE = "Samsung Refrigerator (231A)"

# A fixed entry id: a random one could contain a searched string by accident.
ENTRY_ID = "samsung_ble_diagnostics_test"

# The identity frame as it is expected in the diagnostics: hardware MAC zeroed.
FRIDGE_420C_MAC_ZEROED = "420c83075d30414a545245300604010000000000000a0204"

# An identity frame whose hardware MAC differs from the Bluetooth address.
OTHER_WIFI_MAC = bytes.fromhex("a4b5c6d7e8f9")
FRIDGE_420C_OTHER_MAC = FRIDGE_420C[:15] + OTHER_WIFI_MAC + FRIDGE_420C[21:]

# The identifiers of the refrigerator as bytes: its Bluetooth address, the
# hardware MAC of the identity frame above and the serial tail in ASCII.
ADDRESS_BYTES = bytes.fromhex(FRIDGE_ADDRESS.replace(":", ""))
SERIAL_TAIL_BYTES = SERIAL_TAIL.encode()
IDENTIFIERS = [
    pytest.param(ADDRESS_BYTES, id="bluetooth_address"),
    pytest.param(ADDRESS_BYTES[::-1], id="bluetooth_address_reversed"),
    pytest.param(OTHER_WIFI_MAC, id="hardware_mac"),
    pytest.param(OTHER_WIFI_MAC[::-1], id="hardware_mac_reversed"),
    pytest.param(SERIAL_TAIL_BYTES, id="serial_tail"),
]
# The start of status frames whose remaining bytes the decoder does not read,
# and whether the appliance state is taken from such a frame: a refrigerator
# frame with one record of an unknown tag, which is not, and the frame of an
# appliance type without a known layout, which is.
FRIDGE_UNKNOWN_RECORD = "421f0000017e06"
HOOD_HEADER = "421f7800"
UNREAD_FRAMES = [
    pytest.param(0x00, FRIDGE_UNKNOWN_RECORD, False, id="fridge_unknown_record"),
    pytest.param(0x78, HOOD_HEADER, True, id="hood"),
]
HOOD_TITLE = "Samsung Hood (231A)"

# What the entities of the refrigerator hold after an identity frame and
# FRIDGE_IDLE, as the diagnostics show it.
FRIDGE_ENTITY_VALUES = {
    "binary_sensor": {
        "smartthings_onboarded": True,
        "door": False,
        "power_cool": False,
        "power_freeze": False,
        "quick_control_alert": False,
    },
    "sensor": {
        "signal_strength": -60,
        "setup_id": "RE06",
        "wifi_mac": REDACTED,
        "device_type": "refrigerator",
        "fridge_temperature": 37,
        "freezer_temperature": 0,
    },
}


def manufacturer_structure(payload: bytes) -> bytes:
    """Return the raw ``0xFF`` AD structure carrying a Samsung payload."""
    return bytes([len(payload) + 3, 0xFF, 0x75, 0x00]) + payload


def raw_adv(payload: bytes, *, flags: int) -> bytes:
    """Return the raw ADV_IND data of the appliance: flags + manufacturer data."""
    return bytes([0x02, 0x01, flags]) + manufacturer_structure(payload)


# Scan response of the identity set: serial tail, complete local name, padding.
RAW_SCAN_RSP = manufacturer_structure(SCAN_RSP) + b"\x07\x09Fridge" + bytes(11)

# The ways a scanner can deliver identity frame, status frame and serial tail.
DELIVERIES: dict[str, list[dict[str, Any]]] = {
    # A passive scanner plus a stand-alone scan response.
    "separate_frames": [
        {"payload": FRIDGE_420C},
        {"payload": FRIDGE_IDLE},
        {"payload": SCAN_RSP},
    ],
    # CoreBluetooth appends the scan response to either frame.
    "concatenated_frames": [
        {"payload": FRIDGE_420C_WITH_SCAN_RSP},
        {"payload": FRIDGE_IDLE_WITH_SCAN_RSP},
    ],
    # An actively scanning proxy: the scan response hides the identity frame
    # in the manufacturer data, the raw advertising data holds both.
    "proxy_raw_data": [
        {
            "payload": SCAN_RSP,
            "raw": raw_adv(FRIDGE_420C, flags=0x04) + RAW_SCAN_RSP,
            "source": "esp32-proxy",
        },
        {
            "payload": FRIDGE_IDLE,
            "raw": raw_adv(FRIDGE_IDLE, flags=0x02) + bytes(31),
            "source": "esp32-proxy",
        },
    ],
}


async def setup_diagnostics_entry(
    hass: HomeAssistant,
    *,
    address: str = FRIDGE_ADDRESS,
    title: str = DEFAULT_TITLE,
    device_type: int | None = 0x00,
    serial_tail: str | None = SERIAL_TAIL,
) -> MockConfigEntry:
    """Set up a config entry with a fixed entry id."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id=ENTRY_ID,
        unique_id=address,
        title=title,
        data={CONF_DEVICE_TYPE: device_type, CONF_SERIAL_TAIL: serial_tail},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    return entry


async def inject_all(
    hass: HomeAssistant, advertisements: list[dict[str, Any]], **kwargs: Any
) -> None:
    """Inject advertisements and wait for everything they start.

    The wait includes background tasks: the first advertisement of an
    appliance starts a Bluetooth discovery flow, which aborts because the
    appliance is already configured and leaves its discovery key on the entry.
    """
    for advertisement in advertisements:
        inject_service_info(hass, make_service_info(**{**advertisement, **kwargs}))
        await hass.async_block_till_done()
    await hass.async_block_till_done(wait_background_tasks=True)


def hex_forms(data: bytes) -> set[str]:
    """Return the usual ways to write bytes as lower case hex."""
    return {data.hex(), data.hex(":"), data.hex("-"), data.hex(" ")}


def address_forms(address: bytes) -> set[str]:
    """Return the ways to write an address, as written and as transmitted."""
    return hex_forms(address) | hex_forms(address[::-1])


def unread_frame(start: str, *parts: bytes) -> bytes:
    """Return a status frame that goes on with bytes the decoder does not read."""
    return (bytes.fromhex(start) + b"".join(parts)).ljust(24, b"\xff")


def find_leaks(
    diagnostics: Any,
    *,
    address: str,
    title: str,
    wifi_mac: bytes | None = None,
    serial_tail: str | None = SERIAL_TAIL,
) -> list[str]:
    """Return every identifying string found anywhere in the diagnostics.

    The whole result is serialised and searched case-insensitively, so a value
    cannot hide in a nested field or inside a longer string such as a frame.
    """
    haystack = json.dumps(diagnostics).lower()
    address_bytes = bytes.fromhex(address.replace(":", ""))
    needles = {title.lower()} | address_forms(address_bytes)
    if wifi_mac is not None:
        needles |= address_forms(wifi_mac)
    if serial_tail is not None:
        needles |= {serial_tail.lower()} | hex_forms(serial_tail.encode())
    return sorted(needle for needle in needles if needle in haystack)


def without_discovery_keys(diagnostics: dict[str, Any]) -> dict[str, Any]:
    """Return the diagnostics without the discovery keys of the config entry."""
    entry = {
        key: value
        for key, value in diagnostics["entry"].items()
        if key != "discovery_keys"
    }
    return {**diagnostics, "entry": entry}


def test_find_leaks_detects_every_form() -> None:
    """Test the leak search itself recognises each identifier and notation."""
    leaky = {
        "nested": [
            {"a": "prefix AA:BB:CC:00:23:1A suffix"},
            {"b": "420c83075d30414a54524530060401aabbcc00231a0a0204"},
            {"c": "AA-BB-CC-00-23-1A", "d": "aa bb cc 00 23 1a"},
            {"e": "serial 231A", "f": "421f000032333141", "g": "32:33:31:41"},
            {"h": "My Samsung Refrigerator (231A)"},
            {"i": "a4:b5:c6:d7:e8:f9", "j": "00A4B5C6D7E8F900"},
            {"k": "421f78001a2300ccbbaaff", "l": "ffF9E8D7C6B5A4ff"},
        ]
    }

    assert find_leaks(
        leaky, address=FRIDGE_ADDRESS, title=DEFAULT_TITLE, wifi_mac=OTHER_WIFI_MAC
    ) == sorted(
        {
            "aa:bb:cc:00:23:1a",
            "aabbcc00231a",
            "aa-bb-cc-00-23-1a",
            "aa bb cc 00 23 1a",
            "231a",
            "32333141",
            "32:33:31:41",
            "samsung refrigerator (231a)",
            "a4:b5:c6:d7:e8:f9",
            "a4b5c6d7e8f9",
            "1a2300ccbbaa",
            "f9e8d7c6b5a4",
        }
    )
    assert (
        find_leaks({"ok": [1, None, "421f0000"]}, address=FRIDGE_ADDRESS, title="x")
        == []
    )


@pytest.mark.parametrize("delivery", list(DELIVERIES))
async def test_diagnostics_refrigerator(
    hass: HomeAssistant, hass_client: ClientSessionGenerator, delivery: str
) -> None:
    """Test the diagnostics hold the decoded state and the status frame."""
    entry = await setup_diagnostics_entry(hass)
    await inject_all(hass, DELIVERIES[delivery])

    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    assert set(diagnostics) == {
        "entry",
        "available",
        "appliance",
        "entity_values",
        "frames",
        "last_advertisement",
    }
    assert diagnostics["available"] is True
    assert diagnostics["entry"]["domain"] == DOMAIN
    assert diagnostics["entry"]["title"] == REDACTED
    assert diagnostics["entry"]["unique_id"] == REDACTED
    assert diagnostics["entry"]["data"] == {
        CONF_DEVICE_TYPE: 0x00,
        CONF_SERIAL_TAIL: REDACTED,
    }
    assert diagnostics["appliance"] == {
        "serial_tail": REDACTED,
        "identity": {
            "mn_id": "0AJT",
            "setup_id": "RE06",
            "owned": True,
            "wifi_mac": REDACTED,
            "raw_hex": REDACTED,
        },
        "status": {
            "device_type_id": 0x00,
            "device_type_name": "REFRIGERATOR",
            "product_group": "refrigerator",
            "version": 0,
            "door_open": False,
            "quick_control_alert": False,
            "power_cool": False,
            "power_freeze": False,
            "mode_icons": [],
            "remaining_minutes_total": None,
            "operation_status": None,
            "smart_control_enabled": None,
            "power_on": None,
            "progress_pct": None,
            "progress_state": None,
            "cooking_state": None,
            "cavity_type": None,
            "vacuum_state": None,
            "vacuum_charge_state": None,
            "raw_hex": REDACTED,
        },
        "latest_status_frame": {"raw_hex": REDACTED, "tlv_complete": True},
        "retained_temperatures": {
            "fridge": {"value": 37, "unit": "F"},
            "freezer": {"value": 0, "unit": "F"},
        },
        "retained_door_open": False,
        "zones": ["fridge", "freezer"],
    }
    assert diagnostics["entity_values"] == FRIDGE_ENTITY_VALUES
    assert diagnostics["frames"] == {
        "status": FRIDGE_IDLE.hex(),
        "latest_status": FRIDGE_IDLE.hex(),
        "identity_mac_zeroed": FRIDGE_420C_MAC_ZEROED,
    }
    assert diagnostics["last_advertisement"] == {
        "rssi": -60,
        "connectable": False,
        "has_raw_data": delivery == "proxy_raw_data",
    }


@pytest.mark.parametrize("delivery", list(DELIVERIES))
@pytest.mark.parametrize("title", [DEFAULT_TITLE, "Kitchen Fridge"])
async def test_diagnostics_redact_identifiers(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    delivery: str,
    title: str,
) -> None:
    """Test no identifier is left in what the integration itself reports.

    The discovery keys Home Assistant stores on the entry are left out here;
    ``test_diagnostics_never_contain_the_address`` covers them.
    """
    entry = await setup_diagnostics_entry(hass, title=title)
    await inject_all(hass, DELIVERIES[delivery])

    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    assert entry.title == title
    assert diagnostics["appliance"]["identity"] is not None
    assert diagnostics["appliance"]["status"] is not None
    assert (
        find_leaks(
            without_discovery_keys(diagnostics), address=FRIDGE_ADDRESS, title=title
        )
        == []
    )


async def test_configured_appliance_gets_a_discovery_key(hass: HomeAssistant) -> None:
    """Test Home Assistant stores the Bluetooth address on a configured entry.

    This is done by Home Assistant, not by the integration: the discovery flow
    of an appliance that is already set up aborts, and its discovery key is
    remembered on the existing entry. It is why ``discovery_keys`` must be
    redacted from the diagnostics as well.
    """
    entry = await setup_diagnostics_entry(hass)
    assert not entry.discovery_keys

    await inject_all(hass, DELIVERIES["separate_frames"])

    (discovery_key,) = entry.discovery_keys[bluetooth.DOMAIN]
    assert discovery_key.key == FRIDGE_ADDRESS
    assert hass.config_entries.flow.async_progress_by_handler(DOMAIN) == []


@pytest.mark.parametrize("delivery", list(DELIVERIES))
async def test_diagnostics_never_contain_the_address(
    hass: HomeAssistant, hass_client: ClientSessionGenerator, delivery: str
) -> None:
    """Test the complete diagnostics never reveal the Bluetooth address."""
    entry = await setup_diagnostics_entry(hass)
    await inject_all(hass, DELIVERIES[delivery])

    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    assert find_leaks(diagnostics, address=FRIDGE_ADDRESS, title=DEFAULT_TITLE) == []


@pytest.mark.parametrize(
    "identity",
    [FRIDGE_420C_OTHER_MAC, FRIDGE_420C_OTHER_MAC + SCAN_RSP],
    ids=["24_bytes", "32_bytes"],
)
async def test_diagnostics_redact_hardware_mac(
    hass: HomeAssistant, hass_client: ClientSessionGenerator, identity: bytes
) -> None:
    """Test a hardware MAC unlike the Bluetooth address is removed everywhere."""
    entry = await setup_diagnostics_entry(hass)
    await inject_all(hass, [{"payload": identity}, {"payload": FRIDGE_DOOR_OPEN}])
    assert entry.runtime_data.appliance.wifi_mac == "A4:B5:C6:D7:E8:F9"

    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    assert diagnostics["appliance"]["identity"]["wifi_mac"] == REDACTED
    assert diagnostics["appliance"]["identity"]["raw_hex"] == REDACTED
    assert diagnostics["appliance"]["status"]["door_open"] is True
    # The sensor that shows the hardware MAC holds it too.
    assert diagnostics["entity_values"]["sensor"]["wifi_mac"] == REDACTED
    assert diagnostics["frames"] == {
        "status": FRIDGE_DOOR_OPEN.hex(),
        "latest_status": FRIDGE_DOOR_OPEN.hex(),
        "identity_mac_zeroed": FRIDGE_420C_MAC_ZEROED,
    }
    assert (
        find_leaks(
            without_discovery_keys(diagnostics),
            address=FRIDGE_ADDRESS,
            title=DEFAULT_TITLE,
            wifi_mac=OTHER_WIFI_MAC,
        )
        == []
    )


async def test_diagnostics_keep_retained_temperature(
    hass: HomeAssistant, hass_client: ClientSessionGenerator
) -> None:
    """Test the temperature remembered during Power Cool is reported."""
    entry = await setup_diagnostics_entry(hass)
    await inject_all(hass, [{"payload": FRIDGE_IDLE}, {"payload": FRIDGE_POWER_COOL}])

    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    assert diagnostics["appliance"]["identity"] is None
    assert diagnostics["appliance"]["status"]["power_cool"] is True
    assert diagnostics["appliance"]["status"]["mode_icons"] == ["0xD1"]
    assert diagnostics["appliance"]["retained_temperatures"] == {
        "fridge": {"value": 37, "unit": "F"},
        "freezer": {"value": 0, "unit": "F"},
    }
    assert diagnostics["frames"] == {
        "status": FRIDGE_POWER_COOL.hex(),
        "latest_status": FRIDGE_POWER_COOL.hex(),
        "identity_mac_zeroed": None,
    }


@pytest.mark.parametrize(
    "unmerged",
    [
        pytest.param(FRIDGE_IDLE[:17], id="cut-in-door-record"),
        *UNRECOGNISED_STATUS_ARRAYS,
        *IMPOSSIBLE_LENGTH_STATUS_ARRAYS,
    ],
)
async def test_diagnostics_show_frame_that_was_not_merged(
    hass: HomeAssistant, hass_client: ClientSessionGenerator, unmerged: bytes
) -> None:
    """Test the frame received last is reported beside the one the state is from."""
    entry = await setup_diagnostics_entry(hass)
    await inject_all(hass, [{"payload": FRIDGE_DOOR_OPEN}, {"payload": unmerged}])

    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    # The state is still the one of the last frame that could be read in full.
    assert diagnostics["appliance"]["status"]["door_open"] is True
    assert diagnostics["appliance"]["retained_door_open"] is True
    assert diagnostics["appliance"]["retained_temperatures"] == {
        "fridge": {"value": 37, "unit": "F"},
        "freezer": {"value": 0, "unit": "F"},
    }
    assert diagnostics["appliance"]["latest_status_frame"] == {
        "raw_hex": REDACTED,
        "tlv_complete": False,
    }
    assert diagnostics["frames"] == {
        "status": FRIDGE_DOOR_OPEN.hex(),
        "latest_status": unmerged.hex(),
        "identity_mac_zeroed": None,
    }


@pytest.mark.parametrize("scan_response", [b"", SCAN_RSP], ids=["24_bytes", "32_bytes"])
async def test_diagnostics_follow_layout_that_is_never_merged(
    hass: HomeAssistant, hass_client: ClientSessionGenerator, scan_response: bytes
) -> None:
    """Test a refrigerator with another layout shows its latest frame, not its first."""
    entry = await setup_diagnostics_entry(hass)
    await inject_all(
        hass,
        [
            {"payload": FRIDGE_OTHER_LAYOUT + scan_response},
            {"payload": FRIDGE_OTHER_LAYOUT_LATER + scan_response},
        ],
    )

    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    # Only the header of a frame was used: it names the appliance.
    assert diagnostics["appliance"]["status"]["device_type_name"] == "REFRIGERATOR"
    assert diagnostics["appliance"]["status"]["door_open"] is None
    assert diagnostics["appliance"]["latest_status_frame"] == {
        "raw_hex": REDACTED,
        "tlv_complete": False,
    }
    assert diagnostics["appliance"]["retained_temperatures"] == {}
    assert diagnostics["appliance"]["zones"] == []
    assert diagnostics["entity_values"] == {
        "binary_sensor": {},
        "sensor": {"signal_strength": -60, "device_type": "refrigerator"},
    }
    assert diagnostics["frames"] == {
        "status": "421f0000",
        "latest_status": FRIDGE_OTHER_LAYOUT_LATER.hex(),
        "identity_mac_zeroed": None,
    }
    assert (
        find_leaks(
            without_discovery_keys(diagnostics),
            address=FRIDGE_ADDRESS,
            title=DEFAULT_TITLE,
        )
        == []
    )


@pytest.mark.parametrize(("device_type", "start", "merged"), UNREAD_FRAMES)
@pytest.mark.parametrize("identifier", IDENTIFIERS)
async def test_diagnostics_mask_identifier_inside_status_frame(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    device_type: int,
    start: str,
    merged: bool,
    identifier: bytes,
) -> None:
    """Test an identifier being masked in a frame whose layout is not read."""
    frame = unread_frame(start, identifier)
    title = DEFAULT_TITLE if device_type == 0x00 else HOOD_TITLE
    entry = await setup_diagnostics_entry(hass, title=title, device_type=device_type)
    await inject_all(hass, [{"payload": FRIDGE_420C_OTHER_MAC}, {"payload": frame}])
    assert entry.title == title

    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    # Each byte of the identifier is masked and every other byte stays in place.
    masked = (start + REDACTED_BYTE * len(identifier)).ljust(48, "f")
    assert len(masked) == len(frame.hex())
    assert diagnostics["frames"] == {
        "status": masked if merged else "421f0000",
        "latest_status": masked,
        "identity_mac_zeroed": FRIDGE_420C_MAC_ZEROED,
    }
    assert (
        find_leaks(
            without_discovery_keys(diagnostics),
            address=FRIDGE_ADDRESS,
            title=title,
            wifi_mac=OTHER_WIFI_MAC,
        )
        == []
    )


@pytest.mark.parametrize("between", [b"", b"\x00"], ids=["adjacent", "apart"])
@pytest.mark.parametrize("identifier", IDENTIFIERS)
async def test_diagnostics_mask_every_occurrence_of_identifier(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    identifier: bytes,
    between: bytes,
) -> None:
    """Test an identifier that a frame holds twice being masked both times."""
    frame = unread_frame(HOOD_HEADER, identifier, between, identifier)
    assert len(frame) == 24
    entry = await setup_diagnostics_entry(hass, title=HOOD_TITLE, device_type=0x78)
    await inject_all(hass, [{"payload": FRIDGE_420C_OTHER_MAC}, {"payload": frame}])

    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    hidden = REDACTED_BYTE * len(identifier)
    masked = (HOOD_HEADER + hidden + between.hex() + hidden).ljust(48, "f")
    assert diagnostics["frames"] == {
        "status": masked,
        "latest_status": masked,
        "identity_mac_zeroed": FRIDGE_420C_MAC_ZEROED,
    }
    assert (
        find_leaks(
            without_discovery_keys(diagnostics),
            address=FRIDGE_ADDRESS,
            title=HOOD_TITLE,
            wifi_mac=OTHER_WIFI_MAC,
        )
        == []
    )


@pytest.mark.parametrize("identifier", IDENTIFIERS)
async def test_diagnostics_mask_identifier_inside_identity_frame(
    hass: HomeAssistant, hass_client: ClientSessionGenerator, identifier: bytes
) -> None:
    """Test an identifier in an identity frame, beside the hardware MAC it names."""
    # A synthetic identity frame that ends with its hardware MAC and goes on
    # with an identifier where the three bytes of padding would be. Whatever
    # of the identifier does not fit into those is cut off with the rest.
    identity = FRIDGE_420C_OTHER_MAC[:21] + identifier
    assert len(identity) > 24
    entry = await setup_diagnostics_entry(hass)
    await inject_all(hass, [{"payload": identity}, {"payload": FRIDGE_IDLE}])
    assert entry.runtime_data.appliance.wifi_mac == "A4:B5:C6:D7:E8:F9"

    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    # The hardware MAC is zeroed, as in every identity frame, and each byte
    # of the identifier after it is masked.
    assert diagnostics["frames"] == {
        "status": FRIDGE_IDLE.hex(),
        "latest_status": FRIDGE_IDLE.hex(),
        "identity_mac_zeroed": FRIDGE_420C_MAC_ZEROED[:42] + REDACTED_BYTE * 3,
    }
    assert (
        find_leaks(
            without_discovery_keys(diagnostics),
            address=FRIDGE_ADDRESS,
            title=DEFAULT_TITLE,
            wifi_mac=OTHER_WIFI_MAC,
        )
        == []
    )


@pytest.mark.parametrize("identifier", IDENTIFIERS)
async def test_diagnostics_mask_identifier_split_by_scan_response_cut(
    hass: HomeAssistant, hass_client: ClientSessionGenerator, identifier: bytes
) -> None:
    """Test no part of an identifier being left where the frame is cut."""
    # The identifier starts two bytes before the end of the primary payload.
    start = HOOD_HEADER + "00" * 18
    frame = bytes.fromhex(start) + identifier
    assert len(frame) > 24
    entry = await setup_diagnostics_entry(hass, title=HOOD_TITLE, device_type=0x78)
    await inject_all(hass, [{"payload": FRIDGE_420C_OTHER_MAC}, {"payload": frame}])

    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    masked = start + REDACTED_BYTE * 2
    assert diagnostics["frames"]["status"] == masked
    assert diagnostics["frames"]["latest_status"] == masked


@pytest.mark.parametrize(
    "delivered",
    [
        pytest.param([{"payload": SCAN_RSP}], id="serial_tail_broadcast"),
        pytest.param([], id="serial_tail_from_entry"),
    ],
)
async def test_diagnostics_mask_serial_tail_appended_to_short_frame(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    delivered: list[dict[str, Any]],
) -> None:
    """Test a scan response that follows a primary payload shorter than usual."""
    # Sixteen bytes of status, then the scan response: 24 bytes, so nothing
    # tells the decoder that a scan response was appended.
    start = HOOD_HEADER + "0102030405060708090a0b0c"
    frame = bytes.fromhex(start) + SCAN_RSP
    assert len(frame) == 24
    entry = await setup_diagnostics_entry(hass, title=HOOD_TITLE, device_type=0x78)
    await inject_all(hass, [*delivered, {"payload": frame}])

    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    masked = start + REDACTED_BYTE * 4 + SCAN_RSP[4:].hex()
    assert diagnostics["frames"]["status"] == masked
    assert diagnostics["frames"]["latest_status"] == masked
    assert (
        find_leaks(
            without_discovery_keys(diagnostics),
            address=FRIDGE_ADDRESS,
            title=HOOD_TITLE,
        )
        == []
    )


@pytest.mark.parametrize(
    "placeholder", [b"\xff" * 6, bytes(6)], ids=["all_ff", "all_zero"]
)
async def test_diagnostics_do_not_mask_padding(
    hass: HomeAssistant, hass_client: ClientSessionGenerator, placeholder: bytes
) -> None:
    """Test a hardware MAC of one repeated byte not being taken for an identifier."""
    identity = FRIDGE_420C[:15] + placeholder + FRIDGE_420C[21:]
    # A frame that holds an identifier, which is masked, and runs of the
    # placeholder's byte, which are data or padding and stay.
    start = HOOD_HEADER + placeholder.hex() * 2
    frame = unread_frame(start, ADDRESS_BYTES)
    entry = await setup_diagnostics_entry(hass, title=HOOD_TITLE, device_type=0x78)
    await inject_all(hass, [{"payload": identity}, {"payload": frame}])

    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    masked = (start + REDACTED_BYTE * 6).ljust(48, "f")
    assert diagnostics["frames"]["status"] == masked
    assert diagnostics["frames"]["latest_status"] == masked


@pytest.mark.parametrize(
    "address",
    [
        pytest.param("kitchen-refrigerator", id="not_hex"),
        # How macOS names a device: an identifier in place of the address.
        pytest.param(
            "-".join(["AABBCCDD", "0000", "4000", "8000", "AABBCC00231A"]),  # noqa: FLY002
            id="identifier",
        ),
    ],
)
async def test_diagnostics_of_appliance_not_named_by_hardware_address(
    hass: HomeAssistant, hass_client: ClientSessionGenerator, address: str
) -> None:
    """Test the frames of an appliance that the Bluetooth stack names otherwise."""
    frame = unread_frame(HOOD_HEADER, SERIAL_TAIL_BYTES)
    entry = await setup_diagnostics_entry(
        hass, address=address, title=HOOD_TITLE, device_type=0x78
    )
    await inject_all(hass, [{"payload": frame}], address=address)

    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    assert diagnostics["entry"]["unique_id"] == REDACTED
    masked = (HOOD_HEADER + REDACTED_BYTE * 4).ljust(48, "f")
    assert diagnostics["frames"] == {
        "status": masked,
        "latest_status": masked,
        "identity_mac_zeroed": None,
    }


async def test_diagnostics_explain_entities_restored_by_reload(
    hass: HomeAssistant, hass_client: ClientSessionGenerator
) -> None:
    """Test the values kept across a reload are reported beside the empty state."""
    entry = await setup_diagnostics_entry(hass)
    # The last frame before the reload, which is replayed after it, has no status.
    await inject_all(hass, [{"payload": FRIDGE_DOOR_OPEN}, {"payload": FRIDGE_420C}])
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    door = er.async_get(hass).async_get_entity_id(
        "binary_sensor", DOMAIN, f"{FRIDGE_ADDRESS}-door"
    )
    assert door is not None
    assert hass.states.get(door).state == STATE_ON

    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    # The reloaded entry has not heard a status frame yet ...
    assert diagnostics["appliance"]["status"] is None
    assert diagnostics["appliance"]["latest_status_frame"] is None
    assert diagnostics["appliance"]["retained_door_open"] is None
    assert diagnostics["appliance"]["retained_temperatures"] == {}
    assert diagnostics["frames"] == {
        "status": None,
        "latest_status": None,
        "identity_mac_zeroed": FRIDGE_420C_MAC_ZEROED,
    }
    # ... and its entities show what they showed before the reload.
    assert diagnostics["entity_values"] == {
        **FRIDGE_ENTITY_VALUES,
        "binary_sensor": {**FRIDGE_ENTITY_VALUES["binary_sensor"], "door": True},
    }
    assert (
        find_leaks(
            without_discovery_keys(diagnostics),
            address=FRIDGE_ADDRESS,
            title=DEFAULT_TITLE,
        )
        == []
    )


@pytest.mark.parametrize(
    ("known", "retained"),
    [(FRIDGE_DOOR_OPEN, True), (FRIDGE_IDLE, False)],
    ids=["open", "closed"],
)
@pytest.mark.parametrize(
    "silent",
    [
        pytest.param(
            bytes.fromhex("421f0000040103014d220103002822030100" + "0401f0ffffff"),
            id="door-byte-0x00",
        ),
        pytest.param(
            bytes.fromhex("421f0000030103014d2201030028220401f0" + "ff" * 6),
            id="no-door-record",
        ),
    ],
)
async def test_diagnostics_explain_retained_door(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    known: bytes,
    retained: bool,
    silent: bytes,
) -> None:
    """Test the door kept from an earlier frame is reported beside the frame's."""
    entry = await setup_diagnostics_entry(hass)
    await inject_all(hass, [{"payload": known}, {"payload": silent}])
    assert entry.runtime_data.appliance.door_open is retained

    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    # The latest frame does not say where the door is; the entity still does.
    assert diagnostics["appliance"]["status"]["door_open"] is None
    assert diagnostics["appliance"]["retained_door_open"] is retained
    assert diagnostics["frames"]["status"] == silent.hex()


async def test_diagnostics_before_any_advertisement(
    hass: HomeAssistant, hass_client: ClientSessionGenerator
) -> None:
    """Test the diagnostics of an appliance that was not heard yet."""
    entry = await setup_diagnostics_entry(hass)
    await hass.async_block_till_done(wait_background_tasks=True)

    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    assert diagnostics["available"] is False
    assert diagnostics["entry"]["title"] == REDACTED
    assert diagnostics["entry"]["unique_id"] == REDACTED
    assert diagnostics["entry"]["data"] == {
        CONF_DEVICE_TYPE: 0x00,
        CONF_SERIAL_TAIL: REDACTED,
    }
    assert diagnostics["appliance"] == {
        "serial_tail": None,
        "identity": None,
        "status": None,
        "latest_status_frame": None,
        "retained_temperatures": {},
        "retained_door_open": None,
        "zones": [],
    }
    assert diagnostics["entity_values"] == {"binary_sensor": {}, "sensor": {}}
    assert diagnostics["frames"] == {
        "status": None,
        "latest_status": None,
        "identity_mac_zeroed": None,
    }
    assert diagnostics["last_advertisement"] is None
    # Nothing was discovered yet, so the complete output can be searched.
    assert find_leaks(diagnostics, address=FRIDGE_ADDRESS, title=DEFAULT_TITLE) == []


async def test_diagnostics_before_anything_is_known(
    hass: HomeAssistant, hass_client: ClientSessionGenerator
) -> None:
    """Test the diagnostics of an entry without a type or a serial tail."""
    entry = await setup_diagnostics_entry(
        hass, title="Samsung Appliance", device_type=None, serial_tail=None
    )

    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    assert diagnostics["available"] is False
    assert diagnostics["entry"]["title"] == REDACTED
    assert diagnostics["entry"]["unique_id"] == REDACTED
    assert diagnostics["entry"]["data"] == {
        CONF_DEVICE_TYPE: None,
        CONF_SERIAL_TAIL: None,
    }
    assert diagnostics["appliance"]["status"] is None
    assert diagnostics["frames"] == {
        "status": None,
        "latest_status": None,
        "identity_mac_zeroed": None,
    }
    assert diagnostics["last_advertisement"] is None
    assert (
        find_leaks(
            diagnostics,
            address=FRIDGE_ADDRESS,
            title="Samsung Appliance",
            serial_tail=None,
        )
        == []
    )


async def test_diagnostics_washer(
    hass: HomeAssistant, hass_client: ClientSessionGenerator
) -> None:
    """Test the diagnostics of a washer."""
    entry = await setup_diagnostics_entry(
        hass,
        address=WASHER_ADDRESS,
        title="Samsung Washer",
        device_type=0x20,
        serial_tail=None,
    )
    await inject_all(
        hass, [{"payload": WASHER_RUNNING}], address=WASHER_ADDRESS, rssi=-48
    )

    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    assert diagnostics["available"] is True
    assert diagnostics["entry"]["title"] == REDACTED
    assert diagnostics["entry"]["unique_id"] == REDACTED
    assert diagnostics["entry"]["data"] == {
        CONF_DEVICE_TYPE: 0x20,
        CONF_SERIAL_TAIL: None,
    }
    assert diagnostics["appliance"] == {
        "serial_tail": None,
        "identity": None,
        "status": {
            "device_type_id": 0x20,
            "device_type_name": "WASHER",
            "product_group": "living",
            "version": 1,
            "door_open": None,
            "quick_control_alert": None,
            "power_cool": False,
            "power_freeze": False,
            "mode_icons": [],
            "remaining_minutes_total": 85,
            "operation_status": "running",
            "smart_control_enabled": True,
            "power_on": True,
            "progress_pct": 42,
            "progress_state": "none",
            "cooking_state": None,
            "cavity_type": None,
            "vacuum_state": None,
            "vacuum_charge_state": None,
            "raw_hex": REDACTED,
        },
        # A washer frame has no status array to be complete.
        "latest_status_frame": {"raw_hex": REDACTED, "tlv_complete": False},
        "retained_temperatures": {},
        "retained_door_open": None,
        "zones": [],
    }
    assert diagnostics["entity_values"] == {
        "binary_sensor": {"smart_control": True, "power": True},
        "sensor": {
            "signal_strength": -48,
            "device_type": "washer",
            "operation_status": "running",
            "remaining_time": 85,
            "progress": 42,
            "cycle_phase": "none",
        },
    }
    assert diagnostics["frames"] == {
        "status": WASHER_RUNNING.hex(),
        "latest_status": WASHER_RUNNING.hex(),
        "identity_mac_zeroed": None,
    }
    assert diagnostics["last_advertisement"] == {
        "rssi": -48,
        "connectable": False,
        "has_raw_data": False,
    }
    assert (
        find_leaks(
            without_discovery_keys(diagnostics),
            address=WASHER_ADDRESS,
            title="Samsung Washer",
            serial_tail=None,
        )
        == []
    )


async def test_diagnostics_washer_with_serial_tail(
    hass: HomeAssistant, hass_client: ClientSessionGenerator
) -> None:
    """Test a serial tail appended to a washer frame is cut off and redacted."""
    entry = await setup_diagnostics_entry(
        hass,
        address=WASHER_ADDRESS,
        title="Samsung Washer",
        device_type=0x20,
        serial_tail=None,
    )
    await inject_all(
        hass, [{"payload": WASHER_RUNNING + SCAN_RSP}], address=WASHER_ADDRESS
    )
    assert entry.title == "Samsung Washer (231A)"

    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    assert diagnostics["entry"]["data"] == {
        CONF_DEVICE_TYPE: 0x20,
        CONF_SERIAL_TAIL: REDACTED,
    }
    assert diagnostics["appliance"]["serial_tail"] == REDACTED
    assert diagnostics["appliance"]["status"]["raw_hex"] == REDACTED
    assert diagnostics["appliance"]["latest_status_frame"]["raw_hex"] == REDACTED
    assert diagnostics["frames"]["status"] == WASHER_RUNNING.hex()
    assert diagnostics["frames"]["latest_status"] == WASHER_RUNNING.hex()
    assert (
        find_leaks(
            without_discovery_keys(diagnostics),
            address=WASHER_ADDRESS,
            title=entry.title,
        )
        == []
    )
