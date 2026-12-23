"""Tests for the stateful appliance view (burst merging and retention)."""

from collections.abc import Buffer, Mapping
import json
from typing import get_type_hints

import pytest

from custom_components.samsung_ble.protocol import (
    CompartmentTemp,
    DaDeviceType,
    ProductGroup,
    SamsungAppliance,
    SamsungIdentity420C,
    SamsungScanResponse,
    SamsungStatus421F,
)

from . import (
    FRIDGE_420C,
    FRIDGE_420C_WITH_SCAN_RSP,
    FRIDGE_CELSIUS,
    FRIDGE_DOOR_OPEN,
    FRIDGE_IDLE,
    FRIDGE_IDLE_WITH_SCAN_RSP,
    FRIDGE_OTHER_LAYOUT,
    FRIDGE_OTHER_LAYOUT_LATER,
    FRIDGE_POWER_COOL,
    FRIDGE_POWER_FREEZE,
    FRIDGE_SETPOINT_36F,
    IMPOSSIBLE_LENGTH_STATUS_ARRAYS,
    OVEN_COOKING,
    SCAN_RSP,
    UNRECOGNISED_STATUS_ARRAYS,
    WASHER_RUNNING,
    load_fixture,
)

BOTH_RAPID_MODES = bytes.fromhex("421f0000040201d10201d00301f00401f0ffffffffffffff")

# Refrigerator frames of which not every announced record can be read. Each of
# the cut ones stops after records that would make sense on their own.
INCOMPLETE_FRAMES = [
    pytest.param(FRIDGE_IDLE[:10], id="cut-after-fridge-temperature"),
    pytest.param(FRIDGE_POWER_COOL[:13], id="cut-after-power-cool-and-freezer"),
    pytest.param(FRIDGE_DOOR_OPEN[:17], id="cut-in-door-record"),
    pytest.param(FRIDGE_DOOR_OPEN[:18], id="cut-after-door-record"),
    pytest.param(bytes.fromhex("421f0000"), id="header"),
    *UNRECOGNISED_STATUS_ARRAYS,
    *IMPOSSIBLE_LENGTH_STATUS_ARRAYS,
]


def test_empty_appliance() -> None:
    """Nothing is known before the first frame."""
    appliance = SamsungAppliance()
    assert appliance.device_type_id is None
    assert appliance.product_group is None
    assert appliance.door_open is None
    assert appliance.power_cool is None
    assert appliance.temperature("fridge") is None
    assert appliance.cooking is None
    assert appliance.as_dict() == {
        "serial_tail": None,
        "identity": None,
        "status": None,
        "latest_status_frame": None,
        "retained_temperatures": {},
        "retained_door_open": None,
        "zones": [],
    }


def test_identity_then_status_are_merged() -> None:
    """Alternating bursts build one state; neither erases the other."""
    appliance = SamsungAppliance()

    assert isinstance(appliance.update(FRIDGE_420C_WITH_SCAN_RSP), SamsungIdentity420C)
    assert appliance.wifi_mac == "AA:BB:CC:00:23:1A"
    assert appliance.setup_id == "RE06"
    assert appliance.owned is True
    assert appliance.serial_tail == "231A"
    assert appliance.device_type_id is None

    assert isinstance(appliance.update(FRIDGE_DOOR_OPEN), SamsungStatus421F)
    assert appliance.product_group is ProductGroup.REFRIGERATOR
    assert appliance.device_type_name == "REFRIGERATOR"
    assert appliance.door_open is True
    assert appliance.wifi_mac == "AA:BB:CC:00:23:1A"
    assert appliance.serial_tail == "231A"

    # A later identity burst without scan response keeps status and serial.
    appliance.update(FRIDGE_420C)
    assert appliance.door_open is True
    assert appliance.serial_tail == "231A"


def test_serial_tail_from_standalone_scan_response() -> None:
    """A lone scan-response payload only contributes the serial tail."""
    appliance = SamsungAppliance()
    appliance.update(FRIDGE_IDLE)
    assert appliance.serial_tail is None
    assert isinstance(appliance.update(SCAN_RSP), SamsungScanResponse)
    assert appliance.serial_tail == "231A"
    assert appliance.temperature("fridge").value == 37


def test_unknown_payload_leaves_state_untouched() -> None:
    """Frames of other Samsung products never disturb the state."""
    appliance = SamsungAppliance()
    appliance.update(FRIDGE_IDLE)
    before = appliance.as_dict()
    assert appliance.update(bytes.fromhex("420401010000")) is None
    assert appliance.update(b"") is None
    assert appliance.as_dict() == before


def test_power_cool_retains_fridge_temperature() -> None:
    """The fridge temperature survives its TLV being replaced by 0xD1."""
    appliance = SamsungAppliance()
    appliance.update(FRIDGE_IDLE)
    assert appliance.power_cool is False

    appliance.update(FRIDGE_POWER_COOL)
    assert appliance.power_cool is True
    assert appliance.power_freeze is False
    assert appliance.temperature("fridge").value == 37
    assert appliance.temperature("fridge").unit == "F"
    assert appliance.temperature("freezer").value == 0

    appliance.update(FRIDGE_SETPOINT_36F)
    assert appliance.power_cool is False
    assert appliance.temperature("fridge").value == 36


def test_power_freeze_retains_freezer_temperature() -> None:
    """The freezer temperature survives its TLV being replaced by 0xD0."""
    appliance = SamsungAppliance()
    appliance.update(FRIDGE_IDLE)
    appliance.update(FRIDGE_POWER_FREEZE)
    assert appliance.power_freeze is True
    assert appliance.power_cool is False
    assert appliance.temperature("freezer").value == 0
    assert appliance.temperature("fridge").value == 37
    appliance.update(FRIDGE_IDLE)
    assert appliance.power_freeze is False


def test_both_rapid_modes_retain_both_temperatures() -> None:
    """With both icons active, both compartments keep their last value."""
    appliance = SamsungAppliance()
    appliance.update(FRIDGE_IDLE)
    appliance.update(BOTH_RAPID_MODES)
    assert appliance.power_cool is True
    assert appliance.power_freeze is True
    assert appliance.temperature("fridge").value == 37
    assert appliance.temperature("freezer").value == 0


def test_power_cool_before_any_temperature() -> None:
    """Started during Power Cool: the fridge zone is known, its value is not."""
    appliance = SamsungAppliance()
    appliance.update(FRIDGE_POWER_COOL)
    assert appliance.zones == ["freezer", "fridge"]
    assert appliance.temperature("fridge") is None
    assert appliance.temperature("freezer").value == 0
    appliance.update(FRIDGE_IDLE)
    assert appliance.temperature("fridge").value == 37


def test_compartment_removed_without_mode_icon_is_forgotten() -> None:
    """Without a mode icon, a vanished compartment has no reading any more."""
    appliance = SamsungAppliance()
    appliance.update(FRIDGE_IDLE)
    # Complete frame: only the freezer and the door, no mode icon.
    appliance.update(bytes.fromhex("421f0000020103002822" + "0301f0" + "ff" * 11))
    assert appliance.temperature("fridge") is None
    assert appliance.temperature("freezer").value == 0
    # The zone itself stays known, so its entity keeps existing.
    assert "fridge" in appliance.zones


def test_truncated_frame_does_not_forget_temperatures() -> None:
    """A malformed frame must never wipe retained temperatures."""
    appliance = SamsungAppliance()
    appliance.update(FRIDGE_IDLE)
    appliance.update(FRIDGE_IDLE[:6])
    assert appliance.temperature("fridge").value == 37
    assert appliance.temperature("freezer").value == 0
    appliance.update(bytes.fromhex("421f0000"))
    assert appliance.temperature("fridge").value == 37


@pytest.mark.parametrize(
    "malformed",
    [
        pytest.param(bytes.fromhex("421f0000" + "ff" * 20), id="count-byte-is-padding"),
        pytest.param(bytes.fromhex("421f000004" + "ff" * 19), id="only-padding"),
        pytest.param(bytes.fromhex("421f000000" + "ff" * 19), id="count-zero"),
        pytest.param(bytes.fromhex("421f000004"), id="cut-after-count-byte"),
        pytest.param(FRIDGE_DOOR_OPEN[:15], id="cut-at-record-boundary"),
        pytest.param(FRIDGE_DOOR_OPEN[:17], id="cut-in-door-record"),
        *UNRECOGNISED_STATUS_ARRAYS,
        *IMPOSSIBLE_LENGTH_STATUS_ARRAYS,
    ],
)
def test_frame_without_all_announced_records_keeps_state(malformed: bytes) -> None:
    """A status array that cannot be read in full changes nothing that is shown."""
    appliance = SamsungAppliance()
    merged = appliance.update(FRIDGE_DOOR_OPEN)
    before = appliance.as_dict()

    frame = appliance.update(malformed)

    assert isinstance(frame, SamsungStatus421F)
    assert frame.tlv_complete is False
    assert appliance.status is merged
    assert appliance.temperature("fridge") == CompartmentTemp(37, "F")
    assert appliance.temperature("freezer") == CompartmentTemp(0, "F")
    assert appliance.door_open is True
    assert appliance.quick_control_alert is False
    # The frame is still on record as the one received last.
    assert appliance.latest_status is frame
    assert appliance.as_dict() == {
        **before,
        "latest_status_frame": {"raw_hex": malformed.hex(), "tlv_complete": False},
    }


@pytest.mark.parametrize("incomplete", INCOMPLETE_FRAMES)
def test_incomplete_first_frame_only_names_the_appliance(incomplete: bytes) -> None:
    """Nothing but the appliance type is taken from an incomplete first frame."""
    appliance = SamsungAppliance()

    frame = appliance.update(incomplete)

    assert isinstance(frame, SamsungStatus421F)
    assert frame.tlv_complete is False
    # The header is enough to name the appliance.
    assert appliance.device_type_id == DaDeviceType.REFRIGERATOR
    assert appliance.device_type_name == "REFRIGERATOR"
    assert appliance.product_group is ProductGroup.REFRIGERATOR
    assert appliance.version == 0
    # None of the records is used, however plausible each of them is.
    assert appliance.status is not frame
    assert appliance.status == frame.header_only()
    assert appliance.temperatures == {}
    assert appliance.zones == []
    assert appliance.has_door is False
    assert appliance.door_open is None
    assert appliance.power_cool is None
    assert appliance.power_freeze is None
    assert appliance.has_quick_control_alert is False
    assert appliance.quick_control_alert is None
    assert appliance.as_dict()["status"]["raw_hex"] == "421f0000"
    assert appliance.as_dict()["latest_status_frame"] == {
        "raw_hex": incomplete.hex(),
        "tlv_complete": False,
    }

    # The first complete frame is what the state starts from.
    complete = appliance.update(FRIDGE_POWER_COOL)

    assert appliance.status is complete
    assert appliance.latest_status is complete
    assert appliance.zones == ["freezer", "fridge"]
    assert appliance.temperatures == {"freezer": CompartmentTemp(0, "F")}
    assert appliance.door_open is False
    assert appliance.power_cool is True
    assert appliance.power_freeze is False


@pytest.mark.parametrize("incomplete", INCOMPLETE_FRAMES)
def test_incomplete_frames_never_replace_the_header(incomplete: bytes) -> None:
    """A layout that is never read in full keeps naming the appliance."""
    appliance = SamsungAppliance()
    appliance.update(FRIDGE_DOOR_OPEN[:14])
    header = appliance.status

    frame = appliance.update(incomplete)

    assert appliance.status is header
    assert appliance.latest_status is frame
    assert appliance.device_type_name == "REFRIGERATOR"
    assert appliance.temperatures == {}
    assert appliance.zones == []
    assert appliance.door_open is None
    assert appliance.power_cool is None


@pytest.mark.parametrize(
    ("known", "group"),
    [
        pytest.param(WASHER_RUNNING, ProductGroup.LIVING, id="washer"),
        pytest.param(FRIDGE_DOOR_OPEN, ProductGroup.REFRIGERATOR, id="refrigerator"),
    ],
)
def test_incomplete_frame_of_another_type_starts_over(
    known: bytes, group: ProductGroup
) -> None:
    """The header of an incomplete frame is enough to tell the type changed."""
    appliance = SamsungAppliance()
    appliance.update(known)
    assert appliance.product_group is group

    # A wine cellar frame that stops after the first of its two records.
    frame = appliance.update(bytes.fromhex("421f8100020103013412"))

    assert isinstance(frame, SamsungStatus421F)
    assert frame.tlv_complete is False
    assert appliance.device_type_name == "WINE_CELLAR"
    assert appliance.product_group is ProductGroup.REFRIGERATOR
    assert appliance.status == frame.header_only()
    assert appliance.temperatures == {}
    assert appliance.zones == []
    assert appliance.has_door is False
    assert appliance.door_open is None
    assert appliance.power_cool is None
    assert appliance.has_extended_fields is False
    assert appliance.operation_status is None


@pytest.mark.parametrize(
    ("payload", "tlv_complete"),
    [
        pytest.param(FRIDGE_IDLE, True, id="refrigerator"),
        pytest.param(FRIDGE_IDLE_WITH_SCAN_RSP, True, id="refrigerator-32-byte"),
        pytest.param(WASHER_RUNNING, False, id="washer"),
        pytest.param(OVEN_COOKING, False, id="oven"),
    ],
)
def test_latest_status_frame_of_merged_frame(
    payload: bytes, tlv_complete: bool
) -> None:
    """A frame that is merged is also the one received last."""
    appliance = SamsungAppliance()
    assert appliance.latest_status is None

    frame = appliance.update(payload)

    assert appliance.status is frame
    assert appliance.latest_status is frame
    assert appliance.as_dict()["latest_status_frame"] == {
        "raw_hex": payload.hex(),
        "tlv_complete": tlv_complete,
    }

    # Frames that carry no status leave it alone.
    appliance.update(FRIDGE_420C)
    appliance.update(SCAN_RSP)
    assert appliance.latest_status is frame


def test_latest_status_frame_follows_layout_that_is_never_merged() -> None:
    """Each frame of a layout the decoder cannot read replaces the one before."""
    appliance = SamsungAppliance()
    appliance.update(FRIDGE_OTHER_LAYOUT)

    appliance.update(FRIDGE_OTHER_LAYOUT_LATER)

    dumped = appliance.as_dict()
    assert dumped["status"]["raw_hex"] == "421f0000"
    assert dumped["latest_status_frame"] == {
        "raw_hex": FRIDGE_OTHER_LAYOUT_LATER.hex(),
        "tlv_complete": False,
    }
    assert dumped["retained_temperatures"] == {}
    assert dumped["zones"] == []


@pytest.mark.parametrize(
    ("known", "door_open"),
    [(FRIDGE_IDLE, False), (FRIDGE_DOOR_OPEN, True)],
    ids=["closed", "open"],
)
@pytest.mark.parametrize(
    "frame",
    [
        pytest.param(
            bytes.fromhex("421f0000040103014d220103002822030100" + "0401f0ffffff"),
            id="door-byte-0x00",
        ),
        pytest.param(
            bytes.fromhex("421f0000040103014d22010300282203011f" + "0401f0ffffff"),
            id="door-byte-0x1F",
        ),
        pytest.param(
            bytes.fromhex("421f0000040103014d2201030028220301ff" + "0401f0ffffff"),
            id="door-byte-0xFF",
        ),
        pytest.param(
            bytes.fromhex("421f0000030103014d2201030028220401f0" + "ff" * 6),
            id="no-door-record",
        ),
    ],
)
def test_door_keeps_last_known_state(
    known: bytes, door_open: bool, frame: bytes
) -> None:
    """A complete frame that does not say where the door is leaves it alone."""
    appliance = SamsungAppliance()
    appliance.update(known)
    assert appliance.door_open is door_open

    status = appliance.update(frame)

    assert isinstance(status, SamsungStatus421F)
    assert status.tlv_complete is True
    assert status.door_open is None
    assert appliance.status is status
    assert appliance.door_open is door_open
    assert appliance.has_door is True
    # The diagnostics dump shows what the latest frame itself carried, and the
    # door state that is still reported because of an earlier frame.
    dumped = appliance.as_dict()
    assert dumped["status"]["door_open"] is None
    assert dumped["retained_door_open"] is door_open

    # The next documented value is followed again.
    appliance.update(FRIDGE_IDLE if door_open else FRIDGE_DOOR_OPEN)
    assert appliance.door_open is not door_open


def test_door_unknown_until_first_documented_value() -> None:
    """An undocumented door byte in the first frames reports no door state."""
    appliance = SamsungAppliance()
    appliance.update(
        bytes.fromhex("421f0000040103014d220103002822030100" + "0401f0ffffff")
    )
    assert appliance.has_door is False
    assert appliance.door_open is None
    assert appliance.as_dict()["retained_door_open"] is None
    appliance.update(FRIDGE_DOOR_OPEN)
    assert appliance.has_door is True
    assert appliance.door_open is True
    assert appliance.as_dict()["retained_door_open"] is True


def test_unit_change_is_followed() -> None:
    """Switching the panel between Fahrenheit and Celsius changes the unit."""
    appliance = SamsungAppliance()
    appliance.update(FRIDGE_IDLE)
    appliance.update(FRIDGE_CELSIUS)
    assert appliance.temperature("fridge").unit == "C"
    assert appliance.temperature("fridge").value == 3
    assert appliance.temperature("freezer").value == -18


def test_optional_tlvs_are_tracked() -> None:
    """Door and quick-control flags are only reported once seen."""
    appliance = SamsungAppliance()
    appliance.update(bytes.fromhex("421f0000010103014d22" + "ff" * 14))
    assert appliance.has_door is False
    assert appliance.has_quick_control_alert is False
    appliance.update(FRIDGE_IDLE)
    assert appliance.has_door is True
    assert appliance.has_quick_control_alert is True


def test_laundry_extended_fields_are_sticky() -> None:
    """Once a version 1 frame was seen the extended fields stay enabled."""
    appliance = SamsungAppliance()
    appliance.update(WASHER_RUNNING)
    assert appliance.has_extended_fields is True
    assert appliance.remaining_minutes == 85
    assert appliance.operation_status == "running"
    assert appliance.progress_pct == 42
    assert appliance.progress_state == "none"
    assert appliance.power_on is True
    assert appliance.smart_control_enabled is True


def test_cooking_flag() -> None:
    """The cooking flag mirrors the cooking state."""
    appliance = SamsungAppliance()
    appliance.update(OVEN_COOKING)
    assert appliance.cooking is True
    assert appliance.cavity_type == "multi_cavity"
    appliance.update(bytes.fromhex("421f51010102ffffffff"))
    assert appliance.cooking is False
    assert appliance.cooking_state == "standby"


def test_device_type_change_resets_retained_state() -> None:
    """A different appliance type on the same address starts from scratch."""
    appliance = SamsungAppliance()
    appliance.update(FRIDGE_DOOR_OPEN)
    assert appliance.door_open is True
    appliance.update(WASHER_RUNNING)
    assert appliance.product_group is ProductGroup.LIVING
    assert appliance.temperatures == {}
    assert appliance.zones == []
    assert appliance.has_door is False
    assert appliance.door_open is None
    assert appliance.as_dict()["retained_door_open"] is None

    # Back to a refrigerator whose frame has no door record: the door state of
    # the earlier appliance is not carried over.
    appliance.update(bytes.fromhex("421f0000010103014d22" + "ff" * 14))
    assert appliance.product_group is ProductGroup.REFRIGERATOR
    assert appliance.has_door is False
    assert appliance.door_open is None


@pytest.mark.parametrize(
    ("parameter", "expected"),
    [
        ("manufacturer_data", Mapping[int, Buffer] | None),
        ("raw_advertisement", Buffer | None),
    ],
)
def test_update_from_advertisement_is_declared_for_any_buffer(
    parameter: str, expected: object
) -> None:
    """The advertisement entry point declares the buffers it accepts."""
    hints = get_type_hints(SamsungAppliance.update_from_advertisement)
    assert hints[parameter] == expected


def test_as_dict_is_json_serialisable() -> None:
    """The diagnostics dump contains only plain JSON types."""
    appliance = SamsungAppliance()
    appliance.update(FRIDGE_420C_WITH_SCAN_RSP)
    appliance.update(FRIDGE_POWER_COOL)
    dumped = json.loads(json.dumps(appliance.as_dict()))
    assert dumped["identity"]["setup_id"] == "RE06"
    assert dumped["status"]["mode_icons"] == ["0xD1"]
    assert dumped["status"]["product_group"] == "refrigerator"
    assert dumped["retained_temperatures"]["freezer"] == {"value": 0, "unit": "F"}
    assert dumped["retained_door_open"] is False


def test_replay_door_capture() -> None:
    """Replay the real door test: every operator mark closes an open/close pair."""
    capture = load_fixture("rf25c5551sr_door_test.json")
    appliance = SamsungAppliance()
    transitions: list[tuple[float, bool]] = []
    for event in capture["events"]:
        if "hex" not in event:
            continue
        frame = appliance.update(bytes.fromhex(event["hex"]))
        assert frame is not None
        if not transitions or transitions[-1][1] != appliance.door_open:
            if appliance.door_open is not None:
                transitions.append((event["t"], appliance.door_open))

    # closed -> (open -> closed) three times, exactly as performed.
    assert [state for _, state in transitions] == [
        False,
        True,
        False,
        True,
        False,
        True,
        False,
    ]
    assert appliance.serial_tail == "231A"
    assert appliance.wifi_mac == "AA:BB:CC:00:23:1A"
    assert appliance.temperature("fridge").value == 37
    assert appliance.temperature("freezer").value == 0


def test_replay_freezer_drawer_capture() -> None:
    """The freezer drawer reports through the same door byte."""
    capture = load_fixture("rf25c5551sr_freezer_drawer.json")
    appliance = SamsungAppliance()
    cues: dict[str, float] = {}
    opened_at = closed_at = None
    for event in capture["events"]:
        if "cue" in event:
            cues[event["cue"]] = event["t"]
            continue
        was_open = appliance.door_open
        appliance.update(bytes.fromhex(event["hex"]))
        if appliance.door_open and not was_open:
            opened_at = event["t"]
        if was_open and appliance.door_open is False:
            closed_at = event["t"]

    assert opened_at is not None
    assert closed_at is not None
    # The drawer was opened after the open cue and closed after the close cue.
    assert cues["OPEN_CUE"] < opened_at < cues["CLOSE_CUE"] < closed_at


def test_replay_setpoint_capture() -> None:
    """The setpoint change 37 -> 36 -> 37 F is tracked frame by frame."""
    capture = load_fixture("rf25c5551sr_setpoint.json")
    appliance = SamsungAppliance()
    seen: list[int] = []
    for event in capture["events"]:
        if "hex" not in event:
            continue
        appliance.update(bytes.fromhex(event["hex"]))
        temperature = appliance.temperature("fridge")
        if temperature and (not seen or seen[-1] != temperature.value):
            seen.append(temperature.value)
    assert seen == [36, 37]
    assert appliance.temperature("freezer").value == 0
