"""Tests for the Samsung Digital Appliances (BLE) integration.

Frame constants in this module are the manufacturer payload that follows the
``0x0075`` company identifier. The refrigerator frames are real captures from a
Samsung RF25C5551SR/AA with the appliance's hardware address and serial tail
replaced by made-up values; the other appliance frames are synthetic.
"""

import json
from pathlib import Path
from typing import Any

import pytest

FIXTURES = Path(__file__).parent / "fixtures"

FRIDGE_ADDRESS = "AA:BB:CC:00:7C:4E"
FRIDGE_NAME = "Fridge"

# 0x420C identity: mnId "0AJT", setupId "RE06", owned, hardware MAC.
FRIDGE_420C = bytes.fromhex("420c83075d30414a54524530060401aabbcc007c4e0a0204")
# Scan-response manufacturer payload: serial tail "7C4E" + 4 trailing bytes.
SCAN_RSP = bytes.fromhex("3743344504020808")
FRIDGE_420C_WITH_SCAN_RSP = FRIDGE_420C + SCAN_RSP

# 0x421F telemetry.
FRIDGE_IDLE = bytes.fromhex("421f0000040103014d2201030028220301f00401f0ffffff")
FRIDGE_IDLE_WITH_SCAN_RSP = FRIDGE_IDLE + SCAN_RSP
FRIDGE_SETPOINT_36F = bytes.fromhex("421f0000040103014c2201030028220301f00401f0ffffff")
FRIDGE_DOOR_OPEN = bytes.fromhex("421f0000040103014d22010300282203010f0401f0ffffff")
FRIDGE_DOOR_OPEN_WITH_SCAN_RSP = FRIDGE_DOOR_OPEN + SCAN_RSP
# Captured on the same refrigerator with Power Cool, then Power Freeze,
# switched on; see fixtures/rf25c5551sr_power_cool.json and _power_freeze.json.
FRIDGE_POWER_COOL = bytes.fromhex("421f0000040201d101030028220301f00401f0ffffffffff")
FRIDGE_POWER_FREEZE = bytes.fromhex("421f0000040103014d220201d00301f00401f0ffffffffff")
# Synthetic Celsius frame: fridge 3 C, freezer -18 C.
FRIDGE_CELSIUS = bytes.fromhex("421f0000040103012b1201030016120301f00401f0ffffff")

# Synthetic refrigerator status arrays that are structurally sound, so the
# walk over their records ends cleanly, but that hold no record the decoder
# recognises.
UNRECOGNISED_STATUS_ARRAYS = [
    pytest.param(
        bytes.fromhex("421f000004" + "00" * 19), id="only-zero-length-records"
    ),
    pytest.param(
        bytes.fromhex("421f0000010000" + "ff" * 17), id="one-zero-length-record"
    ),
    pytest.param(bytes.fromhex("421f0000017e0155" + "ff" * 16), id="unknown-tag"),
    pytest.param(
        bytes.fromhex("421f00000101024d22" + "ff" * 15),
        id="temperature-record-length-2",
    ),
]
# Synthetic refrigerator status arrays in which a documented tag comes with a
# length it cannot have, next to a record that is fine on its own.
IMPOSSIBLE_LENGTH_STATUS_ARRAYS = [
    pytest.param(
        bytes.fromhex("421f000002" + "01024d22" + "0301f0" + "ff" * 12),
        id="temperature-length-2-then-door",
    ),
    pytest.param(
        bytes.fromhex("421f000002" + "0301f0" + "01024d22" + "ff" * 12),
        id="door-then-temperature-length-2",
    ),
    pytest.param(
        bytes.fromhex("421f000002" + "0104014d2200" + "0301f0" + "ff" * 10),
        id="temperature-length-4-then-door",
    ),
    pytest.param(
        bytes.fromhex("421f000002" + "0200" + "0301f0" + "ff" * 14),
        id="mode-icon-length-0-then-door",
    ),
    pytest.param(
        bytes.fromhex("421f000002" + "0300" + "0301f0" + "ff" * 14),
        id="door-length-0-then-door",
    ),
    pytest.param(
        bytes.fromhex("421f000002" + "0400" + "0301f0" + "ff" * 14),
        id="quick-control-length-0-then-door",
    ),
]
# Two synthetic frames of a refrigerator that arranges its status array in a
# way the decoder does not read: no record of them is understood. They are
# what such a model would broadcast, one after the other.
FRIDGE_OTHER_LAYOUT = bytes.fromhex("421f0000027e01557d020102" + "ff" * 12)
FRIDGE_OTHER_LAYOUT_LATER = bytes.fromhex("421f0000027e01667d020102" + "ff" * 12)

# Synthetic frames for appliance types without a hardware capture.
WASHER_RUNNING = bytes.fromhex("421f200101190f0f0f2a00ffffffffffffffffffffffffff")
WASHER_FINISHED = bytes.fromhex("421f20010000000f0f64c2ffffffffffffffffffffffffff")
OVEN_COOKING = bytes.fromhex("421f51010202ffffffffffffffffffffffffffffffffffff")
OVEN_STANDBY = bytes.fromhex("421f51010102ffffffffffffffffffffffffffffffffffff")
AIR_PURIFIER_ON = bytes.fromhex("421f700081ffffffffffffffffffffffffffffffffffffff")
AIR_PURIFIER_OFF = bytes.fromhex("421f700080ffffffffffffffffffffffffffffffffffffff")
ROBOT_VACUUM_CLEANING = bytes.fromhex(
    "421f80008080ffffffffffffffffffffffffffffffffffff"
)
ROBOT_VACUUM_DOCKED = bytes.fromhex("421f80008100ffffffffffffffffffffffffffffffffffff")

# Other Samsung products that share company id 0x0075 (payload scrubbed).
SAMSUNG_TV_4204 = bytes.fromhex("420401010000000000000000000000000000000000000000")
GALAXY_BUDS_4209 = bytes.fromhex("420901000000000000000000000000000000000000000000")
# A 0x420C identity frame of a non-appliance Samsung product (other mnId).
OTHER_420C = FRIDGE_420C.replace(b"0AJT", b"0AFD")


def load_fixture(name: str) -> dict[str, Any]:
    """Load a JSON capture fixture."""
    return json.loads((FIXTURES / name).read_text())
