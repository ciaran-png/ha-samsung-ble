"""Diagnostics support for Samsung Appliances BLE."""

from collections.abc import Collection
from typing import Any

from homeassistant.components import bluetooth
from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from .const import CONF_SERIAL_TAIL
from .coordinator import SamsungBleConfigEntry
from .protocol import SamsungAppliance, SamsungStatus421F
from .protocol.const import PRIMARY_PAYLOAD_LEN

# The Bluetooth address, the hardware MAC and the serial number tail identify
# one specific appliance; the config entry title embeds the serial tail.
TO_REDACT = {
    "address",
    # Home Assistant records the Bluetooth address an entry was discovered at.
    "discovery_keys",
    "unique_id",
    "title",
    # The field of the identity frame, and the key of the sensor that shows it.
    "wifi_mac",
    "serial_tail",
    CONF_SERIAL_TAIL,
    "raw_hex",
}

# Stands in a frame for one byte of an identifier, as REDACTED does elsewhere
# for a whole value. It is as long as the hex of a byte, so the bytes around
# it stay at their offsets.
REDACTED_BYTE = "**"

# Byte range of the hardware MAC inside an identity frame.
_IDENTITY_MAC = slice(15, 21)


def _address_bytes(address: str | None) -> bytes | None:
    """Return the bytes of a hardware address, or None if it is not one."""
    if address is None:
        return None
    try:
        raw = bytes.fromhex(address.replace(":", "").replace("-", ""))
    except ValueError:
        # Not every Bluetooth stack names a device by its address.
        return None
    # An address of one repeated byte is a placeholder. It identifies nothing
    # and would match the padding of a frame.
    return raw if len(set(raw)) > 1 else None


def _known_identifiers(
    entry: SamsungBleConfigEntry, appliance: SamsungAppliance
) -> set[bytes]:
    """Return what identifies the appliance, as bytes a frame could contain.

    These are the Bluetooth address and the hardware MAC of the identity
    frame, each as it is written and reversed, which is the order Bluetooth
    transmits an address in, and the serial number tail in ASCII.
    """
    identifiers: set[bytes] = set()
    for address in (entry.unique_id, appliance.wifi_mac):
        if (raw := _address_bytes(address)) is not None:
            identifiers |= {raw, raw[::-1]}
    for serial_tail in (appliance.serial_tail, entry.data.get(CONF_SERIAL_TAIL)):
        if serial_tail:
            identifiers.add(serial_tail.encode())
    return identifiers


def _frame_hex(frame: bytes, identifiers: Collection[bytes]) -> str:
    """Return a frame without a concatenated scan response and identifiers.

    The whole frame is searched before it is cut, so that an identifier the
    cut would split leaves no part of itself behind.
    """
    hidden = bytearray(len(frame))
    for identifier in identifiers:
        start = frame.find(identifier)
        while start != -1:
            hidden[start : start + len(identifier)] = b"\x01" * len(identifier)
            start = frame.find(identifier, start + 1)
    return "".join(
        REDACTED_BYTE if masked else f"{byte:02x}"
        for byte, masked in zip(
            frame[:PRIMARY_PAYLOAD_LEN], hidden[:PRIMARY_PAYLOAD_LEN], strict=True
        )
    )


def _status_frame_hex(
    status: SamsungStatus421F | None, identifiers: Collection[bytes]
) -> str | None:
    """Return a status frame as it is needed to improve support for an appliance.

    A status frame carries no identifier, so it is included verbatim. That is
    known of the layouts the decoder reads. For any other layout it is an
    assumption, so a byte sequence that equals a known identifier of the
    appliance is masked wherever it occurs.
    """
    if status is None:
        return None
    return _frame_hex(bytes.fromhex(status.raw_hex), identifiers)


def _identity_frame_hex(raw_hex: str, identifiers: Collection[bytes]) -> str:
    """Return the identity frame with the hardware MAC zeroed."""
    frame = bytearray.fromhex(raw_hex)
    frame[_IDENTITY_MAC] = bytes(len(frame[_IDENTITY_MAC]))
    return _frame_hex(bytes(frame), identifiers)


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: SamsungBleConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    coordinator = entry.runtime_data
    appliance = coordinator.appliance
    identifiers = _known_identifiers(entry, appliance)
    service_info = bluetooth.async_last_service_info(
        hass, coordinator.address, connectable=False
    )
    return {
        "entry": async_redact_data(entry.as_dict(), TO_REDACT),
        "available": coordinator.available,
        "appliance": async_redact_data(appliance.as_dict(), TO_REDACT),
        # What the entities show. After a reload that is still what they
        # showed before it, while the appliance above starts from nothing.
        "entity_values": async_redact_data(
            coordinator.async_entity_values(), TO_REDACT
        ),
        "frames": {
            # The frame the decoded state was read from, and the one received
            # last. They differ when the last one was not merged, as an
            # incomplete refrigerator frame is not. Until a refrigerator has
            # sent a complete frame, "status" is no more than a frame header.
            "status": _status_frame_hex(appliance.status, identifiers),
            "latest_status": _status_frame_hex(appliance.latest_status, identifiers),
            "identity_mac_zeroed": (
                None
                if appliance.identity is None
                else _identity_frame_hex(appliance.identity.raw_hex, identifiers)
            ),
        },
        "last_advertisement": (
            None
            if service_info is None
            else {
                "rssi": service_info.rssi,
                "connectable": service_info.connectable,
                "has_raw_data": service_info.raw is not None,
            }
        ),
    }
