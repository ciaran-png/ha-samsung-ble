"""Stateless decoder for Samsung ``0x0075`` appliance advertisements.

Three kinds of manufacturer payload are understood:

* ``42 0c`` - OCF / SmartThings appliance identity (manufacturer id, setup id,
  onboarding flag, hardware MAC).
* ``42 1f`` - "Device Quick Control" (DQC) cleartext status for a Samsung
  Digital Appliance.
* the 8-byte scan-response payload that carries the last four characters of
  the appliance serial number. Depending on the host Bluetooth stack it shows
  up appended to one of the frames above (32 bytes in total) or on its own.

No function in this module raises on malformed input: anything that cannot be
decoded yields ``None`` (for a whole frame) or a missing field. The entry points
take any bytes-like buffer (``bytes``, ``bytearray`` or ``memoryview``).
"""

from collections.abc import Buffer, Mapping
from dataclasses import dataclass, field

from .const import (
    AD_TYPE_MANUFACTURER_DATA,
    AIR_POWER_OFF_BYTES,
    AIR_POWER_ON_BYTES,
    CAVITY_TYPE_BYTES,
    COOKING_STATE_BYTES,
    DEVICE_TYPE_TO_GROUP,
    DOOR_CLOSED_BYTES,
    DOOR_OPEN_BYTES,
    LIVING_MAX_HOURS,
    LIVING_MAX_MINUTES,
    LIVING_OP_STATUS,
    LIVING_POWER_OFF_BYTES,
    LIVING_POWER_ON_BYTES,
    LIVING_PROGRESS_STATE,
    MN_ID_DIGITAL_APPLIANCES,
    PACKET_PREFIX_DQC_STATUS,
    PACKET_PREFIX_OCF_IDENTITY,
    PRIMARY_PAYLOAD_LEN,
    PROGRESS_MAX_PCT,
    QC_ALERT_HIDE_BYTES,
    QC_ALERT_SHOW_BYTES,
    REF_COMPARTMENT_NAMES,
    REF_MODE_ICON_BASE,
    REF_MODE_ICON_POWER_COOL,
    REF_MODE_ICON_POWER_FREEZE,
    REF_MODE_ICON_ZONE_MASK,
    REF_TAG_DOOR_STATUS,
    REF_TAG_MODE_ICON,
    REF_TAG_QC_NOTIFICATION,
    REF_TAG_TEMP_WITH_ICON,
    REF_ZONE_MAX,
    SAMSUNG_COMPANY_ID,
    SCAN_RESPONSE_PAYLOAD_LEN,
    SERIAL_TAIL_LEN,
    SMART_CONTROL_DISABLED,
    SMART_CONTROL_ENABLED,
    TEMP_OFFSET,
    TEMP_RAW_INVALID,
    TEMP_UNIT_CELSIUS,
    TEMP_UNIT_FAHRENHEIT,
    TLV_PADDING,
    VACUUM_CHARGE_BYTES,
    VACUUM_RUN_BYTES,
    DaDeviceType,
    ProductGroup,
)

UNIT_FAHRENHEIT = "F"
UNIT_CELSIUS = "C"

# Offsets inside the primary 0x420C payload.
_ID_MIN_LEN = 21
_ID_MN_ID = slice(5, 9)
_ID_SETUP_PREFIX = slice(9, 12)
_ID_SETUP_NUMBER = 12
_ID_OWNED = 14
_ID_MAC = slice(15, 21)
_OWNED_STATES = {0x00: False, 0x01: True}

# Offsets inside a 0x421F payload.
_ST_MIN_LEN = 4
_ST_DEVICE_TYPE = 2
_ST_VERSION = 3
_ST_STATUS = 4

_LIVING_BASE_FIELDS = 4
_COMPOSITE_HEADER = 2

# Value lengths of the documented refrigerator records. A temperature is
# exactly zone, value and unit; the other records are read from their first
# byte, so anything from one byte on can be theirs.
_REF_TEMPERATURE_LEN = 3
_REF_FLAG_TAGS = frozenset(
    {REF_TAG_MODE_ICON, REF_TAG_DOOR_STATUS, REF_TAG_QC_NOTIFICATION}
)

_SERIAL_CHARS = frozenset("0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ")


@dataclass(frozen=True, slots=True)
class CompartmentTemp:
    """Temperature of one refrigerator compartment as shown on its panel."""

    value: int
    unit: str  # UNIT_FAHRENHEIT or UNIT_CELSIUS


@dataclass(frozen=True, slots=True)
class SamsungIdentity420C:
    """Decoded ``42 0c`` OCF identity frame."""

    mn_id: str
    setup_id: str
    owned: bool | None
    wifi_mac: str
    serial_tail: str | None = None
    raw_hex: str = ""

    @property
    def is_digital_appliance(self) -> bool:
        """Return True if the frame comes from a Samsung Digital Appliance."""
        return self.mn_id == MN_ID_DIGITAL_APPLIANCES


@dataclass(frozen=True, slots=True)
class SamsungStatus421F:
    """Decoded ``42 1f`` DQC status frame.

    Only the fields of the frame's product group are populated; a field is
    ``None`` when the frame did not carry it or carried an undocumented value.
    """

    device_type_id: int
    device_type_name: str
    product_group: ProductGroup
    version: int
    # Refrigerator / wine cellar (TLV schema)
    temperatures: dict[str, CompartmentTemp] = field(default_factory=dict)
    door_open: bool | None = None
    power_cool: bool = False
    power_freeze: bool = False
    mode_icons: tuple[int, ...] = ()
    quick_control_alert: bool | None = None
    # True when at least one TLV record was recognised (a documented tag with
    # a plausible length), no documented tag came with a length it cannot
    # have, and the walk ended cleanly: after the announced number of records,
    # or earlier at 0xFF padding.
    tlv_complete: bool = False
    # Washer / dryer / dishwasher / AirDresser / composite
    remaining_minutes_total: int | None = None
    operation_status: str | None = None
    smart_control_enabled: bool | None = None
    power_on: bool | None = None
    progress_pct: int | None = None
    progress_state: str | None = None
    has_extended_fields: bool = False
    # Oven / range / microwave / cooktop
    cooking_state: str | None = None
    cavity_type: str | None = None
    # Robot vacuum
    vacuum_state: str | None = None
    vacuum_charge_state: str | None = None
    serial_tail: str | None = None
    raw_hex: str = ""

    @property
    def icon_zones(self) -> tuple[str, ...]:
        """Return the compartments whose temperature slot holds a mode icon."""
        return tuple(
            zone_name(icon & REF_MODE_ICON_ZONE_MASK)
            for icon in self.mode_icons
            if is_zone_mode_icon(icon)
        )

    def header_only(self) -> SamsungStatus421F:
        """Return the frame reduced to its header: appliance type and version.

        Whatever the status bytes of the frame said is left out, and so is a
        serial number tail that was appended to it.
        """
        return SamsungStatus421F(
            device_type_id=self.device_type_id,
            device_type_name=self.device_type_name,
            product_group=self.product_group,
            version=self.version,
            raw_hex=self.raw_hex[: _ST_STATUS * 2],
        )


@dataclass(frozen=True, slots=True)
class SamsungScanResponse:
    """Stand-alone scan-response payload carrying the serial number tail."""

    serial_tail: str
    raw_hex: str = ""


type SamsungFrame = SamsungIdentity420C | SamsungStatus421F | SamsungScanResponse


def zone_name(zone: int) -> str:
    """Return the compartment key for a refrigerator zone id."""
    return REF_COMPARTMENT_NAMES.get(zone, f"zone_{zone}")


def is_zone_mode_icon(icon: int) -> bool:
    """Return True if a tag 0x02 icon is a rapid-cooling icon (``0xD0 | zone``)."""
    return icon & ~REF_MODE_ICON_ZONE_MASK & 0xFF == REF_MODE_ICON_BASE  # 0xD0..0xDF


def device_type_name(type_id: int) -> str:
    """Return the ``DaDeviceType`` name for a device type byte."""
    try:
        return DaDeviceType(type_id).name
    except ValueError:
        return f"UNKNOWN_0x{type_id:02X}"


def _decode_serial_tail(tail: bytes) -> str | None:
    """Decode the four ASCII serial characters at the start of a scan response."""
    chars = tail[:SERIAL_TAIL_LEN]
    if len(chars) < SERIAL_TAIL_LEN:
        return None
    if not all(chr(b) in _SERIAL_CHARS for b in chars):
        return None
    return chars.decode("ascii")


def split_scan_response(raw: Buffer) -> tuple[bytes, str | None]:
    """Split a primary payload from a concatenated scan-response tail.

    The appliance always pads its primary payload to 24 bytes, so everything
    beyond that offset was appended by the host stack from the scan response.
    """
    raw = bytes(raw)
    if len(raw) > PRIMARY_PAYLOAD_LEN:
        return raw[:PRIMARY_PAYLOAD_LEN], _decode_serial_tail(raw[PRIMARY_PAYLOAD_LEN:])
    return raw, None


def _decode_ascii(chunk: bytes) -> str | None:
    """Decode printable ASCII, or return None."""
    if not chunk or not all(0x20 < b < 0x7F for b in chunk):
        return None
    return chunk.decode("ascii")


def _decode_setup_number(value: int) -> str:
    """Render the numeric part of the setup id ("RE0" + 0x06 -> "RE06")."""
    if 0x20 < value < 0x7F and chr(value).isalnum():
        return chr(value)
    if value < 10:
        return str(value)
    return f"{value:02X}"


def parse_420c(raw: Buffer) -> SamsungIdentity420C | None:
    """Parse a ``42 0c`` OCF / appliance identity payload."""
    raw = bytes(raw)
    if not raw.startswith(PACKET_PREFIX_OCF_IDENTITY):
        return None
    adv, serial_tail = split_scan_response(raw)
    if len(adv) < _ID_MIN_LEN:
        return None
    mn_id = _decode_ascii(adv[_ID_MN_ID])
    setup_prefix = _decode_ascii(adv[_ID_SETUP_PREFIX])
    if mn_id is None or setup_prefix is None:
        return None
    return SamsungIdentity420C(
        mn_id=mn_id,
        setup_id=f"{setup_prefix}{_decode_setup_number(adv[_ID_SETUP_NUMBER])}",
        owned=_OWNED_STATES.get(adv[_ID_OWNED]),
        wifi_mac=":".join(f"{b:02X}" for b in adv[_ID_MAC]),
        serial_tail=serial_tail,
        raw_hex=raw.hex(),
    )


def _decode_flag(
    value: int | None, on_bytes: frozenset[int], off_bytes: frozenset[int]
) -> bool | None:
    """Decode a two-state byte; undocumented values are unknown."""
    if value in on_bytes:
        return True
    if value in off_bytes:
        return False
    return None


def _decode_smart_control(value: int | None) -> bool | None:
    if value == SMART_CONTROL_ENABLED:
        return True
    if value == SMART_CONTROL_DISABLED:
        return False
    return None


def _byte(data: bytes, index: int) -> int | None:
    """Return ``data[index]`` or None when the frame is too short."""
    return data[index] if index < len(data) else None


def _parse_temperature(val: bytes) -> tuple[str, CompartmentTemp] | None:
    """Decode a tag 0x01 value: zone, temperature + 40, unit."""
    zone, raw_temp, raw_unit = val
    if zone > REF_ZONE_MAX or raw_temp == TEMP_RAW_INVALID:
        return None
    if raw_unit == TEMP_UNIT_FAHRENHEIT:
        unit = UNIT_FAHRENHEIT
    elif raw_unit == TEMP_UNIT_CELSIUS:
        unit = UNIT_CELSIUS
    else:
        return None
    return zone_name(zone), CompartmentTemp(raw_temp - TEMP_OFFSET, unit)


def _parse_refrigerator(payload: bytes) -> dict[str, object]:
    """Decode the TLV status of a refrigerator / wine cellar."""
    temps: dict[str, CompartmentTemp] = {}
    icons: list[int] = []
    doors: list[bool] = []
    qc_alert: bool | None = None

    tlv_count = payload[0] if payload else 0
    recognised = 0
    malformed = False
    pos = 1
    for _ in range(tlv_count):
        if pos < len(payload) and payload[pos] == TLV_PADDING:
            break  # clean end: fewer records than announced, then padding
        if pos + 2 > len(payload) or pos + 2 + payload[pos + 1] > len(payload):
            # The frame stops before or inside an announced record.
            malformed = True
            break
        tag, length = payload[pos], payload[pos + 1]
        val = payload[pos + 2 : pos + 2 + length]
        pos += 2 + length

        if tag == REF_TAG_TEMP_WITH_ICON:
            plausible = length == _REF_TEMPERATURE_LEN
        elif tag in _REF_FLAG_TAGS:
            plausible = length >= 1
        else:
            continue  # an undocumented tag is skipped, whatever its length
        if not plausible:
            # A documented tag with a length it cannot have: the array is not
            # laid out the way it is read here, so the records next to it
            # cannot be relied on either.
            malformed = True
            continue

        # A recognised record counts even when its value is undocumented: it
        # still shows that the appliance sent a status array we can read.
        recognised += 1
        if tag == REF_TAG_TEMP_WITH_ICON:
            if (temperature := _parse_temperature(val)) is not None:
                temps[temperature[0]] = temperature[1]
        elif tag == REF_TAG_MODE_ICON:
            icons.append(val[0])
        elif tag == REF_TAG_DOOR_STATUS:
            if val[0] in DOOR_OPEN_BYTES:
                doors.append(True)
            elif val[0] in DOOR_CLOSED_BYTES:
                doors.append(False)
        elif tag == REF_TAG_QC_NOTIFICATION:
            if val[0] in QC_ALERT_SHOW_BYTES:
                qc_alert = True
            elif val[0] in QC_ALERT_HIDE_BYTES:
                qc_alert = False

    return {
        "temperatures": temps,
        # Should a model ever report several door records, any open door wins.
        "door_open": any(doors) if doors else None,
        "power_cool": REF_MODE_ICON_POWER_COOL in icons,
        "power_freeze": REF_MODE_ICON_POWER_FREEZE in icons,
        "mode_icons": tuple(icons),
        "quick_control_alert": qc_alert,
        # A status array without a single recognised record (count 0, nothing
        # but padding, or only undocumented records) says nothing about the
        # appliance, so it is not complete.
        "tlv_complete": recognised > 0 and not malformed,
    }


def _parse_living(fields: bytes, *, extended: bool) -> dict[str, object]:
    """Decode the laundry / dishwasher fields starting at ``fields[0]``.

    ``extended`` selects whether the three version >= 1 fields (power, progress
    percentage, progress state) are read.
    """
    if len(fields) < _LIVING_BASE_FIELDS:
        return {}
    hours, minutes = fields[0], fields[1]
    decoded: dict[str, object] = {
        "remaining_minutes_total": (
            hours * 60 + minutes
            if hours <= LIVING_MAX_HOURS and minutes <= LIVING_MAX_MINUTES
            else None
        ),
        "operation_status": LIVING_OP_STATUS.get(fields[2]),
        "smart_control_enabled": _decode_smart_control(fields[3]),
        "has_extended_fields": extended,
    }
    if extended:
        progress = _byte(fields, 5)
        decoded["power_on"] = _decode_flag(
            _byte(fields, 4), LIVING_POWER_ON_BYTES, LIVING_POWER_OFF_BYTES
        )
        decoded["progress_pct"] = (
            progress if progress is not None and progress <= PROGRESS_MAX_PCT else None
        )
        decoded["progress_state"] = LIVING_PROGRESS_STATE.get(_byte(fields, 6))
    return decoded


def _parse_status_fields(
    group: ProductGroup, version: int, payload: bytes
) -> dict[str, object]:
    """Decode the status bytes that follow the 4-byte 0x421F envelope."""
    if group is ProductGroup.REFRIGERATOR:
        return _parse_refrigerator(payload)

    if group is ProductGroup.LIVING:
        return _parse_living(payload, extended=version >= 1)

    if group is ProductGroup.COMPOSITE:
        # payload[0] = main device type, payload[1] = sub-version, then the
        # laundry fields of the primary drum. The extended fields are decoded
        # when either version byte announces them.
        sub_version = _byte(payload, 1)
        extended = version >= 1 or (
            sub_version is not None and 1 <= sub_version < TLV_PADDING
        )
        return _parse_living(payload[_COMPOSITE_HEADER:], extended=extended)

    if group is ProductGroup.AIR:
        return {
            "power_on": _decode_flag(
                _byte(payload, 0), AIR_POWER_ON_BYTES, AIR_POWER_OFF_BYTES
            )
        }

    if group is ProductGroup.COOKTOP:
        return {
            "cooking_state": COOKING_STATE_BYTES.get(_byte(payload, 0)),
            "smart_control_enabled": _decode_smart_control(_byte(payload, 1)),
        }

    if group is ProductGroup.OVEN:
        return {
            "cooking_state": COOKING_STATE_BYTES.get(_byte(payload, 0)),
            # The cavity byte only exists from schema version 1.
            "cavity_type": (
                CAVITY_TYPE_BYTES.get(_byte(payload, 1)) if version >= 1 else None
            ),
        }

    if group is ProductGroup.MICROWAVE:
        return {"cooking_state": COOKING_STATE_BYTES.get(_byte(payload, 0))}

    if group is ProductGroup.ROBOT_VACUUM:
        return {
            "vacuum_state": VACUUM_RUN_BYTES.get(_byte(payload, 0)),
            "vacuum_charge_state": VACUUM_CHARGE_BYTES.get(_byte(payload, 1)),
        }

    return {}


def parse_421f(raw: Buffer) -> SamsungStatus421F | None:
    """Parse a ``42 1f`` Device Quick Control (DQC) status payload."""
    raw = bytes(raw)
    if not raw.startswith(PACKET_PREFIX_DQC_STATUS):
        return None
    adv, serial_tail = split_scan_response(raw)
    if len(adv) < _ST_MIN_LEN:
        return None
    device_type_id = adv[_ST_DEVICE_TYPE]
    version = adv[_ST_VERSION]
    group = DEVICE_TYPE_TO_GROUP.get(device_type_id, ProductGroup.OTHER)
    return SamsungStatus421F(
        device_type_id=device_type_id,
        device_type_name=device_type_name(device_type_id),
        product_group=group,
        version=version,
        serial_tail=serial_tail,
        raw_hex=raw.hex(),
        **_parse_status_fields(group, version, adv[_ST_STATUS:]),  # type: ignore[arg-type]
    )


def parse_scan_response(raw: Buffer) -> SamsungScanResponse | None:
    """Parse a stand-alone scan-response payload ("231A" + 4 trailing bytes)."""
    raw = bytes(raw)
    if len(raw) != SCAN_RESPONSE_PAYLOAD_LEN:
        return None
    if (serial_tail := _decode_serial_tail(raw)) is None:
        return None
    return SamsungScanResponse(serial_tail=serial_tail, raw_hex=raw.hex())


def parse_samsung_manufacturer_data(raw: Buffer) -> SamsungFrame | None:
    """Decode any Samsung ``0x0075`` manufacturer payload we understand."""
    raw = bytes(raw)
    if raw.startswith(PACKET_PREFIX_DQC_STATUS):
        return parse_421f(raw)
    if raw.startswith(PACKET_PREFIX_OCF_IDENTITY):
        return parse_420c(raw)
    return parse_scan_response(raw)


def is_supported_frame(frame: SamsungFrame | None) -> bool:
    """Return True if a frame proves the sender is a Samsung Digital Appliance.

    A DQC status frame is only ever sent by an appliance. An identity frame is
    shared with other Samsung products, so it must carry the appliance
    manufacturer id. A lone scan response proves nothing.
    """
    if isinstance(frame, SamsungStatus421F):
        return True
    if isinstance(frame, SamsungIdentity420C):
        return frame.is_digital_appliance
    return False


def iter_raw_manufacturer_payloads(raw_advertisement: Buffer) -> list[bytes]:
    """Return every Samsung manufacturer payload in raw advertising data.

    ``raw_advertisement`` is a sequence of ``<len> <type> <data>`` AD
    structures, possibly an ADV_IND followed by its SCAN_RSP. Host stacks keep
    only one value per company id, so when both PDUs carry Samsung data the
    scan response hides the identity frame; walking the raw bytes recovers it.
    """
    payloads: list[bytes] = []
    data = bytes(raw_advertisement)
    pos = 0
    while pos + 1 < len(data):
        length = data[pos]
        if length == 0:
            pos += 1  # zero padding between / after the structures
            continue
        end = pos + 1 + length
        if end > len(data):
            break
        if (
            data[pos + 1] == AD_TYPE_MANUFACTURER_DATA
            and length >= 3
            and int.from_bytes(data[pos + 2 : pos + 4], "little") == SAMSUNG_COMPANY_ID
        ):
            payloads.append(data[pos + 4 : end])
        pos = end
    return payloads


def collect_payloads(
    manufacturer_data: Mapping[int, Buffer] | None, raw_advertisement: Buffer | None
) -> list[bytes]:
    """Return the distinct Samsung payloads of one advertisement, in order."""
    payloads = (
        []
        if raw_advertisement is None
        else iter_raw_manufacturer_payloads(raw_advertisement)
    )
    value = manufacturer_data.get(SAMSUNG_COMPANY_ID) if manufacturer_data else None
    if value is not None:
        # Converted before it is tested: a buffer need not have a length.
        payload = bytes(value)
        if payload and payload not in payloads:
            payloads.append(payload)
    return payloads
