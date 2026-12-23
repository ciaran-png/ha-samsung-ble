"""Helpers shared by the tests: feeding advertisements, restarting Home Assistant.

Home Assistant core has similar helpers in ``tests/components/bluetooth``, but
the test-helper package for the oldest supported release does not ship them.
"""

from collections.abc import AsyncGenerator, Callable, Generator
from contextlib import asynccontextmanager, contextmanager
import time
from unittest.mock import patch

from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData

from custom_components.samsung_ble.const import (
    CONF_DEVICE_TYPE,
    CONF_SERIAL_TAIL,
    DOMAIN,
)
from custom_components.samsung_ble.protocol import SAMSUNG_COMPANY_ID
from homeassistant import loader
from homeassistant.components import bluetooth
from homeassistant.components.bluetooth import SOURCE_LOCAL, BluetoothServiceInfoBleak
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.util.unit_system import UnitSystem

from . import FRIDGE_ADDRESS
from .helpers import MockConfigEntry, async_test_home_assistant


def make_service_info(
    payload: bytes | None,
    *,
    address: str = FRIDGE_ADDRESS,
    name: str | None = None,
    rssi: int = -60,
    connectable: bool = False,
    source: str = SOURCE_LOCAL,
    raw: bytes | None = None,
    company_id: int = SAMSUNG_COMPANY_ID,
    monotonic_time: float | None = None,
) -> BluetoothServiceInfoBleak:
    """Build the service info a scanner would report for one advertisement.

    ``payload`` is the manufacturer payload after the company id; ``raw`` is
    the raw advertising data, as provided by ESPHome proxies and the Linux
    management socket.
    """
    manufacturer_data = {} if payload is None else {company_id: payload}
    advertisement = AdvertisementData(
        local_name=name,
        manufacturer_data=manufacturer_data,
        service_data={},
        service_uuids=[],
        tx_power=-127,
        rssi=rssi,
        platform_data=(),
    )
    return BluetoothServiceInfoBleak(
        name=name or address,
        address=address,
        rssi=rssi,
        manufacturer_data=manufacturer_data,
        service_data={},
        service_uuids=[],
        source=source,
        device=BLEDevice(address, name, {}),
        advertisement=advertisement,
        connectable=connectable,
        time=time.monotonic() if monotonic_time is None else monotonic_time,
        tx_power=None,
        raw=raw,
    )


def inject_service_info(hass: HomeAssistant, info: BluetoothServiceInfoBleak) -> None:
    """Feed one advertisement to the Bluetooth manager."""
    bluetooth.async_get_advertisement_callback(hass)(info)


async def inject_payload(hass: HomeAssistant, payload: bytes, **kwargs: object) -> None:
    """Inject one manufacturer payload and let Home Assistant process it."""
    inject_service_info(hass, make_service_info(payload, **kwargs))
    await hass.async_block_till_done()


async def setup_entry(
    hass: HomeAssistant,
    *,
    address: str = FRIDGE_ADDRESS,
    title: str = "Samsung Refrigerator (231A)",
    device_type: int | None = 0x00,
    serial_tail: str | None = "231A",
) -> MockConfigEntry:
    """Create and set up a config entry for an appliance."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=address,
        title=title,
        data={CONF_DEVICE_TYPE: device_type, CONF_SERIAL_TAIL: serial_tail},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


@asynccontextmanager
async def async_restart_home_assistant(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    units: UnitSystem,
    before_setup: Callable[[HomeAssistant], None] | None = None,
) -> AsyncGenerator[tuple[HomeAssistant, MockConfigEntry]]:
    """Stop Home Assistant and start a second instance on the same storage.

    Stopping persists the passive update processor data, which the second
    instance loads when its Bluetooth integration is set up. The appliance's
    config entry is set up again but no advertisement is replayed: the new
    Bluetooth manager has never heard the appliance, unless ``before_setup``
    feeds it one. ``before_setup`` runs when Bluetooth is up and the entry is
    not set up yet.
    """
    await hass.async_stop()
    await hass.async_block_till_done()

    async with async_test_home_assistant() as restarted:
        restarted.config.units = units
        restarted.data.pop(loader.DATA_CUSTOM_COMPONENTS)
        try:
            bluetooth_entry = MockConfigEntry(
                domain="bluetooth", unique_id="00:00:00:00:00:01"
            )
            bluetooth_entry.add_to_hass(restarted)
            assert await restarted.config_entries.async_setup(bluetooth_entry.entry_id)
            await restarted.async_block_till_done()

            restarted_entry = MockConfigEntry(
                domain=DOMAIN,
                entry_id=entry.entry_id,
                unique_id=entry.unique_id,
                title=entry.title,
                data=dict(entry.data),
            )
            restarted_entry.add_to_hass(restarted)
            if before_setup is not None:
                before_setup(restarted)
            assert await restarted.config_entries.async_setup(restarted_entry.entry_id)
            await restarted.async_block_till_done()

            yield restarted, restarted_entry
        finally:
            # Always stop the instance: its integrations hold process-wide
            # registrations that the next test needs to be released.
            for loaded_entry in restarted.config_entries.async_entries():
                if loaded_entry.state is ConfigEntryState.LOADED:
                    await restarted.config_entries.async_unload(loaded_entry.entry_id)
            await restarted.async_block_till_done()
            await restarted.async_stop(force=True)


@contextmanager
def patch_bluetooth_time(mock_time: float) -> Generator[None]:
    """Patch the monotonic clock used by the Bluetooth unavailability tracker."""
    with (
        patch(
            "homeassistant.components.bluetooth.MONOTONIC_TIME",
            return_value=mock_time,
        ),
        patch("habluetooth.base_scanner.monotonic_time_coarse", return_value=mock_time),
        patch("habluetooth.manager.monotonic_time_coarse", return_value=mock_time),
    ):
        yield
