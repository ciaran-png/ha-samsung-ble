"""Passive Bluetooth coordinator for a Samsung appliance."""

from collections.abc import Container
from dataclasses import dataclass
import logging
from typing import Any

from homeassistant.components.bluetooth import (
    BluetoothScanningMode,
    BluetoothServiceInfoBleak,
)
from homeassistant.components.bluetooth.passive_update_processor import (
    PassiveBluetoothEntityKey,
    PassiveBluetoothProcessorCoordinator,
    RestoredPassiveBluetoothDataUpdate,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo

from .const import (
    CONF_DEVICE_TYPE,
    CONF_SERIAL_TAIL,
    MANUFACTURER,
    SIGNAL_STRENGTH_MIN_CHANGE,
    SIGNAL_STRENGTH_REFRESH_INTERVAL,
    appliance_name,
    appliance_title,
)
from .protocol import SamsungAppliance

_LOGGER = logging.getLogger(__name__)

type SamsungBleConfigEntry = ConfigEntry[SamsungBleCoordinator]


@dataclass(frozen=True, slots=True)
class SamsungBleData:
    """What the coordinator hands to the platforms for each advertisement."""

    appliance: SamsungAppliance
    # Rate limited: not the RSSI of every single advertisement.
    rssi: int | None
    device_info: DeviceInfo


class SamsungBleCoordinator(PassiveBluetoothProcessorCoordinator[SamsungBleData]):
    """Merge the advertisements of one appliance into a single state."""

    def __init__(self, hass: HomeAssistant, entry: SamsungBleConfigEntry) -> None:
        """Initialize the coordinator."""
        assert entry.unique_id is not None
        self.entry = entry
        self.appliance = SamsungAppliance()
        self._rssi: int | None = None
        self._rssi_time = 0.0
        super().__init__(
            hass,
            _LOGGER,
            address=entry.unique_id,
            mode=BluetoothScanningMode.PASSIVE,
            update_method=self._async_handle_advertisement,
            connectable=False,
        )

    @property
    def device_type_id(self) -> int | None:
        """Return the appliance type, live or as remembered by the entry."""
        if (type_id := self.appliance.device_type_id) is not None:
            return type_id
        return self.entry.data.get(CONF_DEVICE_TYPE)

    @property
    def device_info(self) -> DeviceInfo:
        """Return the device registry description of the appliance."""
        # Built in one call: a device info is a mapping in Home Assistant
        # 2026.10 and a dataclass in current releases, and only the
        # constructor is the same for both.
        if (type_id := self.device_type_id) is None:
            return DeviceInfo(name=self.entry.title, manufacturer=MANUFACTURER)
        return DeviceInfo(
            name=self.entry.title,
            manufacturer=MANUFACTURER,
            model=appliance_name(type_id),
        )

    @callback
    def async_forget_restored_values(self, keep: Container[str]) -> None:
        """Drop the stored entity values, except those of the given entity keys."""
        # The descriptions stay, so the entities are still created; they read
        # unknown until an advertisement carries their value. This only has an
        # effect before the platforms register their processors: registering
        # is what hands the stored values to the entities.
        for platform, restored in list(self.restore_data.items()):
            self.restore_data[platform] = RestoredPassiveBluetoothDataUpdate(
                devices=restored["devices"],
                entity_descriptions=restored["entity_descriptions"],
                entity_names=restored["entity_names"],
                entity_data={
                    key: value
                    for key, value in restored["entity_data"].items()
                    if PassiveBluetoothEntityKey.from_string(key).key in keep
                },
            )

    @callback
    def async_entity_values(self) -> dict[str, dict[str, Any]]:
        """Return the value each entity holds, by platform and entity key."""
        # These are the values the entities publish. After a reload they are
        # the ones from before it until an advertisement replaces them, so
        # they can differ from what the appliance has broadcast since.
        return {
            platform: {
                PassiveBluetoothEntityKey.from_string(key).key: value
                for key, value in data["entity_data"].items()
            }
            for platform, data in sorted(self.async_get_restore_data().items())
        }

    @callback
    def _async_signal_strength(self, service_info: BluetoothServiceInfoBleak) -> int:
        """Return the rate-limited signal strength to publish for an advertisement."""
        # Nearly every advertisement of the appliance reaches the coordinator
        # and the RSSI differs by a dB or two between them. Publishing each
        # one would write a new state several times a second.
        if (
            self._rssi is None
            or abs(service_info.rssi - self._rssi) >= SIGNAL_STRENGTH_MIN_CHANGE
            or service_info.time - self._rssi_time >= SIGNAL_STRENGTH_REFRESH_INTERVAL
        ):
            self._rssi = service_info.rssi
            self._rssi_time = service_info.time
        return self._rssi

    @callback
    def _async_handle_advertisement(
        self, service_info: BluetoothServiceInfoBleak
    ) -> SamsungBleData:
        """Decode one advertisement.

        Called for every *changed* advertisement of the appliance, which also
        includes frames this integration does not decode. It must never raise.
        """
        self.appliance.update_from_advertisement(
            service_info.manufacturer_data, service_info.raw
        )
        self._async_sync_metadata()
        return SamsungBleData(
            appliance=self.appliance,
            rssi=self._async_signal_strength(service_info),
            device_info=self.device_info,
        )

    @callback
    def _async_sync_metadata(self) -> None:
        """Persist what was learned about the appliance since it was set up.

        The appliance type and the serial number tail can arrive after the
        config entry was created (the serial tail is only present in scan
        responses). Remember them, and upgrade the automatically generated
        title and device name - but never a name the user changed.
        """
        entry = self.entry
        updates: dict[str, Any] = {}
        type_id = self.appliance.device_type_id
        if type_id is not None and entry.data.get(CONF_DEVICE_TYPE) != type_id:
            updates[CONF_DEVICE_TYPE] = type_id
        serial_tail = self.appliance.serial_tail
        if serial_tail and entry.data.get(CONF_SERIAL_TAIL) != serial_tail:
            updates[CONF_SERIAL_TAIL] = serial_tail
        if not updates:
            return

        old_title = appliance_title(
            entry.data.get(CONF_DEVICE_TYPE), entry.data.get(CONF_SERIAL_TAIL)
        )
        data = {**entry.data, **updates}
        new_type_id: int | None = data.get(CONF_DEVICE_TYPE)
        new_title = appliance_title(new_type_id, data.get(CONF_SERIAL_TAIL))
        if entry.title == old_title:
            self.hass.config_entries.async_update_entry(
                entry, data=data, title=new_title
            )
        else:
            self.hass.config_entries.async_update_entry(entry, data=data)

        device_registry = dr.async_get(self.hass)
        for device in dr.async_entries_for_config_entry(
            device_registry, entry.entry_id
        ):
            device_registry.async_update_device(
                device.id,
                model=device.model
                if new_type_id is None
                else appliance_name(new_type_id),
                name=new_title if device.name == old_title else device.name,
            )
