"""Tests for the stateless frame decoder.

The refrigerator vectors are real frames captured from a Samsung
RF25C5551SR/AA. The laundry, cooking, air and vacuum vectors are synthetic,
built from the documented layout, because no capture of those appliances
exists yet.
"""

from collections.abc import Buffer, Callable, Mapping
from typing import get_type_hints

import pytest

from custom_components.samsung_ble.protocol import (
    ProductGroup,
    SamsungIdentity420C,
    SamsungScanResponse,
    SamsungStatus421F,
    collect_payloads,
    is_supported_frame,
    parse_420c,
    parse_421f,
    parse_samsung_manufacturer_data,
    parse_scan_response,
)
from custom_components.samsung_ble.protocol.const import DaDeviceType
from custom_components.samsung_ble.protocol.parser import (
    iter_raw_manufacturer_payloads,
    split_scan_response,
)

from . import (
    FRIDGE_420C,
    FRIDGE_420C_WITH_SCAN_RSP,
    FRIDGE_CELSIUS,
    FRIDGE_DOOR_OPEN,
    FRIDGE_DOOR_OPEN_WITH_SCAN_RSP,
    FRIDGE_IDLE,
    FRIDGE_POWER_COOL,
    FRIDGE_POWER_FREEZE,
    FRIDGE_SETPOINT_36F,
    IMPOSSIBLE_LENGTH_STATUS_ARRAYS,
    SCAN_RSP,
    UNRECOGNISED_STATUS_ARRAYS,
)

# --- 0x420C identity ---------------------------------------------------------


def test_identity_with_scan_response() -> None:
    """The 32-byte CoreBluetooth frame carries identity and serial tail."""
    ident = parse_420c(FRIDGE_420C_WITH_SCAN_RSP)
    assert ident is not None
    assert ident.mn_id == "0AJT"
    assert ident.setup_id == "RE06"
    assert ident.owned is True
    assert ident.wifi_mac == "AA:BB:CC:00:23:1A"
    assert ident.serial_tail == "231A"
    assert ident.is_digital_appliance is True


def test_identity_without_scan_response() -> None:
    """The bare 24-byte ADV_IND payload has no serial tail."""
    ident = parse_420c(FRIDGE_420C)
    assert ident is not None
    assert ident.wifi_mac == "AA:BB:CC:00:23:1A"
    assert ident.serial_tail is None


def test_identity_unowned() -> None:
    """Byte 14 is the OCF owned flag."""
    raw = bytearray(FRIDGE_420C)
    raw[14] = 0x00
    ident = parse_420c(bytes(raw))
    assert ident is not None
    assert ident.owned is False


@pytest.mark.parametrize(
    ("number", "expected"),
    [(0x06, "RE06"), (0x00, "RE00"), (0x0A, "RE00A"), (0x36, "RE06"), (0x41, "RE0A")],
)
def test_identity_setup_id_rendering(number: int, expected: str) -> None:
    """The fourth setup id character may be a small integer or ASCII."""
    raw = bytearray(FRIDGE_420C)
    raw[12] = number
    ident = parse_420c(bytes(raw))
    assert ident is not None
    assert ident.setup_id == expected


def test_identity_other_manufacturer_is_not_an_appliance() -> None:
    """A 0x420C frame with another mnId parses but is not supported."""
    raw = FRIDGE_420C.replace(b"0AJT", b"0AFD")
    ident = parse_420c(raw)
    assert ident is not None
    assert ident.mn_id == "0AFD"
    assert ident.is_digital_appliance is False
    assert is_supported_frame(ident) is False


@pytest.mark.parametrize("length", range(21))
def test_identity_truncated(length: int) -> None:
    """Frames too short to hold the MAC are rejected, never raise."""
    assert parse_420c(FRIDGE_420C[:length]) is None


def test_identity_non_ascii_ids_rejected() -> None:
    """Garbage in the ASCII fields means this is not an identity frame."""
    raw = bytearray(FRIDGE_420C)
    raw[5] = 0x00
    assert parse_420c(bytes(raw)) is None


# --- 0x421F refrigerator (hardware-verified) ----------------------------------


def test_refrigerator_idle() -> None:
    """Fridge 37 F, freezer 0 F, doors closed."""
    status = parse_421f(FRIDGE_IDLE)
    assert status is not None
    assert status.device_type_id == DaDeviceType.REFRIGERATOR
    assert status.device_type_name == "REFRIGERATOR"
    assert status.product_group is ProductGroup.REFRIGERATOR
    assert status.version == 0
    assert status.temperatures["fridge"].value == 37
    assert status.temperatures["fridge"].unit == "F"
    assert status.temperatures["freezer"].value == 0
    assert status.temperatures["freezer"].unit == "F"
    assert status.door_open is False
    assert status.power_cool is False
    assert status.power_freeze is False
    assert status.mode_icons == ()
    assert status.quick_control_alert is False
    assert status.tlv_complete is True
    assert status.serial_tail is None


def test_refrigerator_setpoint_36f() -> None:
    """Lowering the setpoint changes the fridge byte from 0x4d to 0x4c."""
    status = parse_421f(FRIDGE_SETPOINT_36F)
    assert status is not None
    assert status.temperatures["fridge"].value == 36
    assert status.temperatures["freezer"].value == 0


def test_refrigerator_door_open_with_scan_response() -> None:
    """Door byte 0x0F means open; the serial tail rides along."""
    status = parse_421f(FRIDGE_DOOR_OPEN_WITH_SCAN_RSP)
    assert status is not None
    assert status.door_open is True
    assert status.serial_tail == "231A"
    assert status.temperatures["fridge"].value == 37


def test_refrigerator_door_closed_table_value() -> None:
    """0x05 is the plugin-table value for a closed door."""
    raw = bytearray(FRIDGE_IDLE)
    raw[17] = 0x05
    status = parse_421f(bytes(raw))
    assert status is not None
    assert status.door_open is False


def test_refrigerator_door_unknown_value() -> None:
    """An undocumented door byte decodes to unknown, not to a guess."""
    raw = bytearray(FRIDGE_IDLE)
    raw[17] = 0x77
    status = parse_421f(bytes(raw))
    assert status is not None
    assert status.door_open is None


def test_refrigerator_power_cool() -> None:
    """Power Cool swaps the fridge temperature TLV for icon 0xD1."""
    status = parse_421f(FRIDGE_POWER_COOL)
    assert status is not None
    assert status.power_cool is True
    assert status.power_freeze is False
    assert status.mode_icons == (0xD1,)
    assert status.icon_zones == ("fridge",)
    assert "fridge" not in status.temperatures
    assert status.temperatures["freezer"].value == 0
    assert status.tlv_complete is True


def test_refrigerator_power_freeze() -> None:
    """Power Freeze swaps the freezer temperature TLV for icon 0xD0."""
    status = parse_421f(FRIDGE_POWER_FREEZE)
    assert status is not None
    assert status.power_freeze is True
    assert status.power_cool is False
    assert status.icon_zones == ("freezer",)
    assert status.temperatures["fridge"].value == 37
    assert "freezer" not in status.temperatures


def test_refrigerator_power_cool_and_freeze_together() -> None:
    """Both rapid modes at once leave no temperature TLV at all."""
    status = parse_421f(
        bytes.fromhex("421f0000040201d10201d00301f00401f0ffffffffffffff")
    )
    assert status is not None
    assert status.power_cool is True
    assert status.power_freeze is True
    assert status.temperatures == {}
    assert status.door_open is False


def test_refrigerator_celsius() -> None:
    """Unit byte 0x12 is Celsius; values below zero decode correctly."""
    status = parse_421f(FRIDGE_CELSIUS)
    assert status is not None
    assert status.temperatures["fridge"].value == 3
    assert status.temperatures["fridge"].unit == "C"
    assert status.temperatures["freezer"].value == -18
    assert status.temperatures["freezer"].unit == "C"


def test_refrigerator_flexzone_and_unknown_zone() -> None:
    """Zone 2 is the FlexZone; other zones get a generic key."""
    status = parse_421f(
        bytes.fromhex("421f0000030103024a22010307502203010fffffffffffff")
    )
    assert status is not None
    assert status.temperatures["flexzone"].value == 34
    assert status.temperatures["zone_7"].value == 40
    assert status.door_open is True


def test_refrigerator_invalid_temperature_and_unit_skipped() -> None:
    """A 0xFF reading or an unknown unit byte yields no temperature."""
    status = parse_421f(
        bytes.fromhex("421f000003010301ff2201030028990301f0ffffffffffff")
    )
    assert status is not None
    assert status.temperatures == {}
    assert status.door_open is False


@pytest.mark.parametrize(
    "device_type",
    [
        DaDeviceType.REFRIGERATOR,
        DaDeviceType.CUBE_REFRIGERATOR,
        DaDeviceType.KIMCHI_REFRIGERATOR,
        DaDeviceType.WINE_CELLAR,
    ],
)
def test_all_tlv_device_types(device_type: DaDeviceType) -> None:
    """All four refrigeration types share the TLV schema."""
    raw = bytearray(FRIDGE_IDLE)
    raw[2] = device_type
    status = parse_421f(bytes(raw))
    assert status is not None
    assert status.product_group is ProductGroup.REFRIGERATOR
    assert status.device_type_name == device_type.name
    assert status.temperatures["fridge"].value == 37


@pytest.mark.parametrize("length", range(33))
def test_refrigerator_truncated_never_raises(length: int) -> None:
    """Every prefix of a real frame either decodes or is rejected."""
    raw = FRIDGE_DOOR_OPEN_WITH_SCAN_RSP[:length]
    status = parse_421f(raw)
    if length < 4:
        assert status is None
    else:
        assert status is not None
        assert status.product_group is ProductGroup.REFRIGERATOR


def test_refrigerator_tlv_count_larger_than_data() -> None:
    """A count byte that overstates the records still ends cleanly at padding."""
    raw = bytearray(FRIDGE_IDLE)
    raw[4] = 9
    status = parse_421f(bytes(raw))
    assert status is not None
    assert status.temperatures["fridge"].value == 37
    assert status.door_open is False
    assert status.tlv_complete is True


def test_refrigerator_tlv_length_overrun() -> None:
    """A TLV length that runs past the frame stops the walk."""
    status = parse_421f(bytes.fromhex("421f0000020103014d2203400f"))
    assert status is not None
    assert status.temperatures["fridge"].value == 37
    assert status.door_open is None
    assert status.tlv_complete is False


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param(bytes.fromhex("421f0000" + "ff" * 20), id="count-byte-is-padding"),
        pytest.param(bytes.fromhex("421f000004" + "ff" * 19), id="only-padding"),
        pytest.param(bytes.fromhex("421f000000" + "ff" * 19), id="count-zero"),
        pytest.param(bytes.fromhex("421f000004"), id="cut-after-count-byte"),
        pytest.param(FRIDGE_DOOR_OPEN[:15], id="cut-at-record-boundary"),
        *UNRECOGNISED_STATUS_ARRAYS,
    ],
)
def test_refrigerator_without_all_announced_records_is_incomplete(raw: bytes) -> None:
    """A status array with no recognised record, or a cut one, is incomplete."""
    status = parse_421f(raw)
    assert status is not None
    assert status.product_group is ProductGroup.REFRIGERATOR
    assert status.door_open is None
    assert status.quick_control_alert is None
    assert status.tlv_complete is False


@pytest.mark.parametrize(
    "record",
    [
        pytest.param("030100", id="door-byte-0x00"),
        pytest.param("010301ff22", id="temperature-0xFF"),
        pytest.param("0103014d99", id="temperature-unit-0x99"),
        pytest.param("0103104d22", id="temperature-zone-0x10"),
        pytest.param("040155", id="quick-control-byte-0x55"),
        pytest.param("03020000", id="door-record-length-2"),
    ],
)
def test_refrigerator_recognised_record_with_undocumented_value_is_complete(
    record: str,
) -> None:
    """A documented tag with a plausible length counts whatever its value says."""
    status = parse_421f(bytes.fromhex("421f000001" + record).ljust(24, b"\xff"))
    assert status is not None
    assert status.temperatures == {}
    assert status.door_open is None
    assert status.quick_control_alert is None
    assert status.tlv_complete is True


@pytest.mark.parametrize(
    "records",
    [
        pytest.param("7e0155" + "0301f0", id="unknown-tag-first"),
        pytest.param("0301f0" + "7e0155", id="unknown-tag-last"),
        pytest.param("0000" + "0301f0", id="zero-length-record-first"),
    ],
)
def test_refrigerator_unrecognised_record_beside_recognised_one(records: str) -> None:
    """A record that is skipped does not spoil the records that are understood."""
    status = parse_421f(bytes.fromhex("421f000002" + records).ljust(24, b"\xff"))
    assert status is not None
    assert status.door_open is False
    assert status.tlv_complete is True


@pytest.mark.parametrize("raw", IMPOSSIBLE_LENGTH_STATUS_ARRAYS)
def test_refrigerator_documented_tag_with_impossible_length_is_incomplete(
    raw: bytes,
) -> None:
    """A documented tag that cannot be read spoils the records next to it."""
    status = parse_421f(raw)
    assert status is not None
    assert status.product_group is ProductGroup.REFRIGERATOR
    assert status.tlv_complete is False


@pytest.mark.parametrize(
    ("raw", "header"),
    [
        pytest.param(FRIDGE_DOOR_OPEN_WITH_SCAN_RSP, "421f0000", id="refrigerator"),
        pytest.param(FRIDGE_POWER_COOL[:13], "421f0000", id="truncated-refrigerator"),
        pytest.param(
            bytes.fromhex("421f8101020201d1"), "421f8101", id="truncated-wine-cellar"
        ),
        pytest.param(bytes.fromhex("421f0000"), "421f0000", id="header"),
    ],
)
def test_status_header_only(raw: bytes, header: str) -> None:
    """The header of a frame names the appliance and carries nothing else."""
    status = parse_421f(raw)
    assert status is not None

    assert status.header_only() == parse_421f(bytes.fromhex(header))
    assert status.header_only().raw_hex == header


def test_refrigerator_fewer_records_than_announced_then_padding() -> None:
    """One recognised record followed by padding is enough for a complete frame."""
    status = parse_421f(bytes.fromhex("421f0000040103014d22" + "ff" * 14))
    assert status is not None
    assert status.temperatures["fridge"].value == 37
    assert status.door_open is None
    assert status.tlv_complete is True


# --- 0x421F positional schemas (table-derived, synthetic vectors) ---------------


def test_washer_version_1() -> None:
    """Washer: 1 h 25 min left, running, 42 %."""
    status = parse_421f(bytes.fromhex("421f200101190f0f0f2a00ffffffffffffffffff"))
    assert status is not None
    assert status.device_type_name == "WASHER"
    assert status.product_group is ProductGroup.LIVING
    assert status.version == 1
    assert status.remaining_minutes_total == 85
    assert status.operation_status == "running"
    assert status.smart_control_enabled is True
    assert status.power_on is True
    assert status.progress_pct == 42
    assert status.progress_state == "none"
    assert status.has_extended_fields is True


def test_washer_version_0_has_no_extended_fields() -> None:
    """Version 0 frames stop after the Smart Control byte."""
    status = parse_421f(bytes.fromhex("421f2000001e05f00f2a00ffffffffffffffffff"))
    assert status is not None
    assert status.remaining_minutes_total == 30
    assert status.operation_status == "paused"
    assert status.smart_control_enabled is False
    assert status.power_on is None
    assert status.progress_pct is None
    assert status.progress_state is None
    assert status.has_extended_fields is False


def test_dishwasher_finished() -> None:
    """Dishwasher: cycle finished, powered off."""
    status = parse_421f(
        bytes.fromhex("421f4001000000f0f164c2ffffffffffffffffffffffffff")
    )
    assert status is not None
    assert status.device_type_name == "DISHWASHER"
    assert status.remaining_minutes_total == 0
    assert status.operation_status == "ready"
    assert status.smart_control_enabled is False
    assert status.power_on is False
    assert status.progress_pct == 100
    assert status.progress_state == "finished"


def test_dryer_delay_and_padding() -> None:
    """0xFF padding in any field decodes to unknown."""
    status = parse_421f(
        bytes.fromhex("421f3001ffff0f0f1fff10ffffffffffffffffffffffffff")
    )
    assert status is not None
    assert status.device_type_name == "DRYER"
    assert status.remaining_minutes_total is None
    assert status.operation_status == "running"
    assert status.power_on is True
    assert status.progress_pct is None
    assert status.progress_state == "delay_wash"


def test_living_progress_state_unknown_byte() -> None:
    """Progress state 0xFF ("unknown") is reported as no value."""
    status = parse_421f(bytes.fromhex("421f200101190f0f0f2affffffffffff"))
    assert status is not None
    assert status.progress_state is None


@pytest.mark.parametrize("length", range(4, 12))
def test_living_truncated_never_raises(length: int) -> None:
    """A short laundry frame decodes whatever fields are present."""
    raw = bytes.fromhex("421f200101190f0f0f2a00")[:length]
    status = parse_421f(raw)
    assert status is not None
    assert status.product_group is ProductGroup.LIVING
    if length < 8:
        assert status.operation_status is None
    else:
        assert status.operation_status == "running"


def test_composite_primary_drum() -> None:
    """Combo units prefix the laundry fields with type and sub-version."""
    status = parse_421f(
        bytes.fromhex("421f2801200100280f0f0f1e00ffffffffffffffffffffff")
    )
    assert status is not None
    assert status.device_type_name == "COMPOSITE_DEVICE"
    assert status.product_group is ProductGroup.COMPOSITE
    assert status.remaining_minutes_total == 40
    assert status.operation_status == "running"
    assert status.smart_control_enabled is True
    assert status.power_on is True
    assert status.progress_pct == 30
    assert status.progress_state == "none"


def test_oven_version_1() -> None:
    """Oven: cooking, multi cavity."""
    status = parse_421f(bytes.fromhex("421f51010202ffffffff"))
    assert status is not None
    assert status.device_type_name == "OVEN"
    assert status.product_group is ProductGroup.OVEN
    assert status.cooking_state == "cooking"
    assert status.cavity_type == "multi_cavity"


def test_oven_version_0_has_no_cavity_byte() -> None:
    """The cavity byte only exists from schema version 1."""
    status = parse_421f(bytes.fromhex("421f51000102ffffffff"))
    assert status is not None
    assert status.cooking_state == "standby"
    assert status.cavity_type is None


def test_microwave() -> None:
    """Microwave: only the cooking state is defined."""
    status = parse_421f(bytes.fromhex("421f520001ffffffffff"))
    assert status is not None
    assert status.product_group is ProductGroup.MICROWAVE
    assert status.cooking_state == "standby"
    assert status.cavity_type is None


def test_cooktop() -> None:
    """Cooktop: byte 1 is Smart Control rather than cavity."""
    status = parse_421f(bytes.fromhex("421f5300020fffffffff"))
    assert status is not None
    assert status.product_group is ProductGroup.COOKTOP
    assert status.cooking_state == "cooking"
    assert status.smart_control_enabled is True
    assert status.cavity_type is None


@pytest.mark.parametrize(
    ("frame", "name", "power"),
    [
        ("421f600081ffffffffff", "AIR_CONDITIONER", True),
        ("421f610080ffffffffff", "SYSTEM_AIR_CONDITIONER", False),
        ("421f700081ffffffffff", "AIR_PURIFIER", True),
        ("421f710080ffffffffff", "AIR_PURIFY_HUMIDIFIER", False),
        ("421f770081ffffffffff", "DEHUMIDIFIER", True),
        ("421f7000ffffffffffff", "AIR_PURIFIER", None),
    ],
)
def test_air_power(frame: str, name: str, power: bool | None) -> None:
    """Air care appliances broadcast a single power byte."""
    status = parse_421f(bytes.fromhex(frame))
    assert status is not None
    assert status.device_type_name == name
    assert status.product_group is ProductGroup.AIR
    assert status.power_on is power


def test_robot_vacuum() -> None:
    """Robot vacuum: cleaning and charge state."""
    status = parse_421f(bytes.fromhex("421f80008080ffffffff"))
    assert status is not None
    assert status.device_type_name == "ROBOT_VACUUM"
    assert status.vacuum_state == "cleaning_active"
    assert status.vacuum_charge_state == "return_to_charge_available"

    docked = parse_421f(bytes.fromhex("421f80008100ffffffff"))
    assert docked is not None
    assert docked.vacuum_state == "cleaning_available"
    assert docked.vacuum_charge_state == "charging_or_docked"


@pytest.mark.parametrize("device_type", [0x39, 0x3A, 0x75, 0x78, 0x90])
def test_types_without_known_layout(device_type: int) -> None:
    """Recognised types with an unknown layout decode to an empty status."""
    status = parse_421f(
        bytes([0x42, 0x1F, device_type, 0x00]) + b"\x01\x02" + b"\xff" * 18
    )
    assert status is not None
    assert status.product_group is ProductGroup.OTHER
    assert status.device_type_name == DaDeviceType(device_type).name
    assert status.power_on is None


def test_unknown_device_type() -> None:
    """A type byte outside the enum is still a DQC frame."""
    status = parse_421f(bytes.fromhex("421fee00ffffffffffff"))
    assert status is not None
    assert status.device_type_name == "UNKNOWN_0xEE"
    assert status.product_group is ProductGroup.OTHER
    assert is_supported_frame(status) is True


# --- scan response and dispatch ------------------------------------------------


def test_scan_response_alone() -> None:
    """ESPHome proxies can deliver the scan response as its own payload."""
    frame = parse_scan_response(SCAN_RSP)
    assert frame == SamsungScanResponse(serial_tail="231A", raw_hex=SCAN_RSP.hex())
    assert is_supported_frame(frame) is False


@pytest.mark.parametrize(
    "raw",
    [b"", b"231A", b"\x00\x01\x02\x03\x04\x02\x08\x08", b"231A\x04\x02\x08\x08\x00"],
)
def test_scan_response_rejects_other_payloads(raw: bytes) -> None:
    """Only an 8-byte payload starting with 4 alphanumerics qualifies."""
    assert parse_scan_response(raw) is None


def test_non_printable_serial_tail_ignored() -> None:
    """A concatenated tail that is not ASCII is dropped, the frame kept."""
    status = parse_421f(FRIDGE_IDLE + bytes.fromhex("00ff10410402080b"))
    assert status is not None
    assert status.serial_tail is None
    assert status.door_open is False


# The scan response rides behind the ADV_IND structures in raw advertising data.
RAW_ADVERTISEMENT = (
    bytes.fromhex("0201021bff7500")
    + FRIDGE_DOOR_OPEN
    + bytes.fromhex("0bff7500")
    + SCAN_RSP
)


@pytest.mark.parametrize("buffer_type", [bytes, bytearray, memoryview])
@pytest.mark.parametrize(
    ("parser", "raw"),
    [
        pytest.param(parse_420c, FRIDGE_420C, id="parse_420c"),
        pytest.param(parse_420c, FRIDGE_420C_WITH_SCAN_RSP, id="parse_420c-32-byte"),
        pytest.param(parse_421f, FRIDGE_DOOR_OPEN, id="parse_421f"),
        pytest.param(
            parse_421f, FRIDGE_DOOR_OPEN_WITH_SCAN_RSP, id="parse_421f-32-byte"
        ),
        pytest.param(parse_scan_response, SCAN_RSP, id="parse_scan_response"),
        pytest.param(split_scan_response, FRIDGE_IDLE, id="split_scan_response"),
        pytest.param(
            split_scan_response,
            FRIDGE_DOOR_OPEN_WITH_SCAN_RSP,
            id="split_scan_response-32-byte",
        ),
        pytest.param(
            parse_samsung_manufacturer_data, FRIDGE_420C_WITH_SCAN_RSP, id="dispatch"
        ),
        pytest.param(
            parse_samsung_manufacturer_data, SCAN_RSP, id="dispatch-scan-response"
        ),
        pytest.param(
            iter_raw_manufacturer_payloads, RAW_ADVERTISEMENT, id="raw-advertisement"
        ),
    ],
)
def test_entry_points_accept_any_bytes_like_buffer(
    parser: Callable[[Buffer], object], raw: bytes, buffer_type: type
) -> None:
    """Every exported entry point decodes a bytearray or memoryview like bytes."""
    expected = parser(raw)
    assert expected

    assert parser(buffer_type(raw)) == expected


@pytest.mark.parametrize("buffer_type", [bytes, bytearray, memoryview])
def test_split_scan_response_returns_bytes(buffer_type: type) -> None:
    """The primary payload comes back as bytes whatever buffer went in."""
    primary, serial_tail = split_scan_response(
        buffer_type(FRIDGE_DOOR_OPEN_WITH_SCAN_RSP)
    )
    assert type(primary) is bytes
    assert primary == FRIDGE_DOOR_OPEN
    assert serial_tail == "231A"

    primary, serial_tail = split_scan_response(buffer_type(FRIDGE_DOOR_OPEN))
    assert type(primary) is bytes
    assert primary == FRIDGE_DOOR_OPEN
    assert serial_tail is None


@pytest.mark.parametrize(
    ("parameter", "expected"),
    [
        ("manufacturer_data", Mapping[int, Buffer] | None),
        ("raw_advertisement", Buffer | None),
    ],
)
def test_collect_payloads_is_declared_for_any_buffer(
    parameter: str, expected: object
) -> None:
    """The advertisement entry point declares the buffers it accepts."""
    assert get_type_hints(collect_payloads)[parameter] == expected


class OpaqueBuffer:
    """A buffer that offers the buffer protocol and nothing else."""

    def __init__(self, data: bytes) -> None:
        """Wrap the bytes to expose."""
        self._data = data

    def __buffer__(self, flags: int, /) -> memoryview:
        """Expose the wrapped bytes."""
        return memoryview(self._data)


def test_collect_payloads_reads_buffer_without_length() -> None:
    """A buffer is read through the buffer protocol, not by its length."""
    assert collect_payloads({0x0075: OpaqueBuffer(b"")}, OpaqueBuffer(b"")) == []
    assert collect_payloads(
        {0x0075: OpaqueBuffer(SCAN_RSP)}, OpaqueBuffer(RAW_ADVERTISEMENT)
    ) == [FRIDGE_DOOR_OPEN, SCAN_RSP]


def test_dispatch() -> None:
    """The dispatcher picks the decoder from the 2-byte prefix."""
    assert isinstance(parse_samsung_manufacturer_data(FRIDGE_420C), SamsungIdentity420C)
    assert isinstance(parse_samsung_manufacturer_data(FRIDGE_IDLE), SamsungStatus421F)
    assert isinstance(parse_samsung_manufacturer_data(SCAN_RSP), SamsungScanResponse)
    assert parse_420c(FRIDGE_IDLE) is None
    assert parse_421f(FRIDGE_420C) is None


@pytest.mark.parametrize(
    "payload_hex",
    [
        "420401010000000000000000000000000000000000000000",  # Samsung TV
        "420901",  # Galaxy Buds family
        "021844a10000000000000000000000000000000000000000",
        "9f36",
        "",
    ],
)
def test_other_samsung_products_are_ignored(payload_hex: str) -> None:
    """Frames of other Samsung products are neither decoded nor supported."""
    frame = parse_samsung_manufacturer_data(bytes.fromhex(payload_hex))
    assert frame is None
    assert is_supported_frame(frame) is False
