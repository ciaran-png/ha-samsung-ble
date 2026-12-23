"""Stateful view of one appliance, merged from its alternating BLE frames.

The appliance radio alternates bursts of ``42 0c`` identity frames and
``42 1f`` status frames, and the scan response adds the serial number tail.
:class:`SamsungAppliance` folds that stream into one coherent state.

It also implements the one piece of memory the protocol requires: while Power
Cool / Power Freeze runs, the refrigerator replaces the affected
compartment's temperature TLV with a mode icon, so the last temperature has to
be remembered until the TLV comes back.

A refrigerator frame whose status array is incomplete (cut short, without a
record that is understood, or with a record that cannot be read) is never
merged: half a frame must not blank a temperature or report a mode as off.
Its header still names the appliance, and the frame itself is kept for the
diagnostics.
"""

from collections.abc import Buffer, Mapping
from dataclasses import dataclass, field
from typing import Any

from .const import ProductGroup
from .parser import (
    CompartmentTemp,
    SamsungFrame,
    SamsungIdentity420C,
    SamsungScanResponse,
    SamsungStatus421F,
    collect_payloads,
    device_type_name,
    parse_samsung_manufacturer_data,
)


@dataclass(slots=True)
class SamsungAppliance:
    """Merged state of a single Samsung appliance."""

    identity: SamsungIdentity420C | None = None
    # The status frame the state is read from. For a refrigerator that is the
    # last complete frame; as long as none was received it is only the header
    # of an incomplete one, which tells the appliance type and nothing else.
    status: SamsungStatus421F | None = None
    # The most recent status frame, whether or not it was merged.
    latest_status: SamsungStatus421F | None = None
    serial_tail: str | None = None
    # Refrigerator state that outlives a single frame. A compartment maps to
    # None once its reading was explicitly lost; compartments that were never
    # read during this session are absent.
    temperatures: dict[str, CompartmentTemp | None] = field(default_factory=dict)
    zones: list[str] = field(default_factory=list)
    has_door: bool = False
    # The last documented door value: a frame with an undocumented door byte or
    # without a door record does not say where the door is.
    last_door_open: bool | None = None
    has_quick_control_alert: bool = False
    # Laundry state that outlives a single frame.
    has_extended_fields: bool = False

    def update(self, raw: Buffer) -> SamsungFrame | None:
        """Fold one ``0x0075`` manufacturer payload into the state.

        Returns the decoded frame, or None if the payload was not understood
        (in which case the state is left untouched). An incomplete
        refrigerator status frame is returned too, but it never becomes
        ``status``: at most its header does.
        """
        frame = parse_samsung_manufacturer_data(raw)
        if isinstance(frame, SamsungIdentity420C):
            self.identity = frame
        elif isinstance(frame, SamsungStatus421F):
            self._merge_status(frame)
        elif not isinstance(frame, SamsungScanResponse):
            return None
        if frame.serial_tail:
            self.serial_tail = frame.serial_tail
        return frame

    def update_from_advertisement(
        self,
        manufacturer_data: Mapping[int, Buffer] | None,
        raw_advertisement: Buffer | None = None,
    ) -> list[SamsungFrame]:
        """Fold every Samsung payload of one advertisement into the state.

        ``raw_advertisement`` is the raw advertising data when the scanner
        provides it. It is walked in addition to ``manufacturer_data`` because
        the latter holds only one value per company id, which lets the scan
        response hide the identity frame.
        """
        return [
            frame
            for payload in collect_payloads(manufacturer_data, raw_advertisement)
            if (frame := self.update(payload)) is not None
        ]

    def _merge_status(self, status: SamsungStatus421F) -> None:
        # Set before anything is decided about the frame: for an appliance
        # whose frames are never merged this is all the diagnostics can show.
        self.latest_status = status
        previous = self.status
        if previous is not None and previous.device_type_id != status.device_type_id:
            # A different appliance type on the same address: start over.
            self.temperatures.clear()
            self.zones.clear()
            self.has_door = False
            self.last_door_open = None
            self.has_quick_control_alert = False
            self.has_extended_fields = False
            previous = None

        if status.product_group is ProductGroup.REFRIGERATOR:
            if not status.tlv_complete:
                # Truncated or malformed: keep the last good frame instead of
                # letting half a frame blank the door and temperatures, or
                # report a mode as off. Without a good frame, the header
                # still says which appliance this is.
                if previous is None:
                    self.status = status.header_only()
                return
            self._merge_refrigerator(status)
        self.status = status
        if status.has_extended_fields:
            self.has_extended_fields = True

    def _merge_refrigerator(self, status: SamsungStatus421F) -> None:
        for zone, temperature in status.temperatures.items():
            self.temperatures[zone] = temperature
            self._add_zone(zone)
        for zone in status.icon_zones:
            self._add_zone(zone)
        if not status.mode_icons:
            # A well-formed frame in which no mode icon displaces a temperature
            # slot: a compartment missing from it really has no reading any
            # more. (While any mode icon is present, missing compartments keep
            # their last temperature.)
            for zone in self.zones:
                if zone not in status.temperatures:
                    self.temperatures[zone] = None
        if status.door_open is not None:
            self.has_door = True
            self.last_door_open = status.door_open
        if status.quick_control_alert is not None:
            self.has_quick_control_alert = True

    def _add_zone(self, zone: str) -> None:
        if zone not in self.zones:
            self.zones.append(zone)

    # -- identity ------------------------------------------------------------

    @property
    def device_type_id(self) -> int | None:
        """Return the ``DaDeviceType`` byte, once a status frame was seen."""
        return self.status.device_type_id if self.status else None

    @property
    def device_type_name(self) -> str | None:
        """Return the ``DaDeviceType`` name, once a status frame was seen."""
        return device_type_name(self.status.device_type_id) if self.status else None

    @property
    def product_group(self) -> ProductGroup | None:
        """Return the schema family, once a status frame was seen."""
        return self.status.product_group if self.status else None

    @property
    def version(self) -> int | None:
        """Return the schema version byte, once a status frame was seen."""
        return self.status.version if self.status else None

    @property
    def setup_id(self) -> str | None:
        """Return the OCF setup id, once an identity frame was seen."""
        return self.identity.setup_id if self.identity else None

    @property
    def wifi_mac(self) -> str | None:
        """Return the hardware MAC, once an identity frame was seen."""
        return self.identity.wifi_mac if self.identity else None

    @property
    def owned(self) -> bool | None:
        """Return whether the appliance is onboarded to SmartThings."""
        return self.identity.owned if self.identity else None

    # -- refrigerator --------------------------------------------------------

    def temperature(self, zone: str) -> CompartmentTemp | None:
        """Return the last known temperature of a compartment."""
        return self.temperatures.get(zone)

    @property
    def door_open(self) -> bool | None:
        """Return True if any door or drawer is open, as last reported."""
        return self.last_door_open

    @property
    def quick_control_alert(self) -> bool | None:
        """Return True if the appliance asks phones to show its popup card."""
        return self.status.quick_control_alert if self.status else None

    def _merged_status(self) -> SamsungStatus421F | None:
        """Return the status, unless it is only the header of an incomplete frame."""
        status = self.status
        if (
            status is not None
            and status.product_group is ProductGroup.REFRIGERATOR
            and not status.tlv_complete
        ):
            return None
        return status

    @property
    def power_cool(self) -> bool | None:
        """Return True while Power Cool runs."""
        status = self._merged_status()
        return status.power_cool if status else None

    @property
    def power_freeze(self) -> bool | None:
        """Return True while Power Freeze runs."""
        status = self._merged_status()
        return status.power_freeze if status else None

    # -- laundry / dishwasher ------------------------------------------------

    @property
    def remaining_minutes(self) -> int | None:
        """Return the remaining cycle time in minutes."""
        return self.status.remaining_minutes_total if self.status else None

    @property
    def operation_status(self) -> str | None:
        """Return ``ready``, ``paused`` or ``running``."""
        return self.status.operation_status if self.status else None

    @property
    def smart_control_enabled(self) -> bool | None:
        """Return True if remote (Smart Control) operation is enabled."""
        return self.status.smart_control_enabled if self.status else None

    @property
    def power_on(self) -> bool | None:
        """Return True if the appliance is switched on."""
        return self.status.power_on if self.status else None

    @property
    def progress_pct(self) -> int | None:
        """Return the cycle progress in percent."""
        return self.status.progress_pct if self.status else None

    @property
    def progress_state(self) -> str | None:
        """Return ``none``, ``delay_wash`` or ``finished``."""
        return self.status.progress_state if self.status else None

    # -- cooking -------------------------------------------------------------

    @property
    def cooking_state(self) -> str | None:
        """Return ``standby`` or ``cooking``."""
        return self.status.cooking_state if self.status else None

    @property
    def cooking(self) -> bool | None:
        """Return True while the appliance is cooking."""
        if (state := self.cooking_state) is None:
            return None
        return state == "cooking"

    @property
    def cavity_type(self) -> str | None:
        """Return ``single_cavity`` or ``multi_cavity``."""
        return self.status.cavity_type if self.status else None

    # -- robot vacuum --------------------------------------------------------

    @property
    def vacuum_state(self) -> str | None:
        """Return the cleaning state of a robot vacuum."""
        return self.status.vacuum_state if self.status else None

    @property
    def vacuum_charge_state(self) -> str | None:
        """Return the charging state of a robot vacuum."""
        return self.status.vacuum_charge_state if self.status else None

    # -- diagnostics ---------------------------------------------------------

    def as_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable dump of the merged state."""
        identity = self.identity
        status = self.status
        latest = self.latest_status
        return {
            "serial_tail": self.serial_tail,
            "identity": None
            if identity is None
            else {
                "mn_id": identity.mn_id,
                "setup_id": identity.setup_id,
                "owned": identity.owned,
                "wifi_mac": identity.wifi_mac,
                "raw_hex": identity.raw_hex,
            },
            "status": None
            if status is None
            else {
                "device_type_id": status.device_type_id,
                "device_type_name": status.device_type_name,
                "product_group": status.product_group.value,
                "version": status.version,
                "door_open": status.door_open,
                "quick_control_alert": status.quick_control_alert,
                "power_cool": status.power_cool,
                "power_freeze": status.power_freeze,
                "mode_icons": [f"0x{icon:02X}" for icon in status.mode_icons],
                "remaining_minutes_total": status.remaining_minutes_total,
                "operation_status": status.operation_status,
                "smart_control_enabled": status.smart_control_enabled,
                "power_on": status.power_on,
                "progress_pct": status.progress_pct,
                "progress_state": status.progress_state,
                "cooking_state": status.cooking_state,
                "cavity_type": status.cavity_type,
                "vacuum_state": status.vacuum_state,
                "vacuum_charge_state": status.vacuum_charge_state,
                "raw_hex": status.raw_hex,
            },
            # The frame received last. A refrigerator frame that is not
            # complete is not merged, so it only shows up here.
            "latest_status_frame": None
            if latest is None
            else {"raw_hex": latest.raw_hex, "tlv_complete": latest.tlv_complete},
            "retained_temperatures": {
                zone: None if temp is None else {"value": temp.value, "unit": temp.unit}
                for zone, temp in self.temperatures.items()
            },
            # The door the entity shows: the last documented value, which a
            # frame without one (status.door_open is None) does not change.
            "retained_door_open": self.last_door_open,
            "zones": list(self.zones),
        }
