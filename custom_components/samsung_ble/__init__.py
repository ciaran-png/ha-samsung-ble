"""Samsung Appliances BLE: passive decoding of Samsung appliance broadcasts.

Samsung Digital Appliances (refrigerators, washers, ovens, ...) broadcast
their state in cleartext Bluetooth LE advertisements. This integration only
listens to those advertisements; it never connects to the appliance.
"""

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.util.hass_dict import HassKey

from .const import DOMAIN, TEMPERATURE_KEYS
from .coordinator import SamsungBleConfigEntry, SamsungBleCoordinator

PLATFORMS: list[Platform] = [Platform.BINARY_SENSOR, Platform.SENSOR]

# Config entries that were set up since Home Assistant started. Not persisted:
# it has to start empty after every restart.
DATA_ENTRIES_SET_UP: HassKey[set[str]] = HassKey(DOMAIN)


async def async_setup_entry(hass: HomeAssistant, entry: SamsungBleConfigEntry) -> bool:
    """Set up a Samsung appliance from a config entry."""
    coordinator = SamsungBleCoordinator(hass, entry)
    entry.runtime_data = coordinator
    # Values stored before a restart are as old as the downtime, and Home
    # Assistant publishes them as soon as any advertisement arrives - also one
    # that carries no status. A door that was closed in the meantime would
    # then briefly read open. Only the temperatures are kept: Power Cool and
    # Power Freeze hide them for hours, and a setpoint is not an event. A
    # reload keeps everything, its values were current when it started.
    entries_set_up = hass.data.setdefault(DATA_ENTRIES_SET_UP, set())
    if entry.entry_id not in entries_set_up:
        entries_set_up.add(entry.entry_id)
        coordinator.async_forget_restored_values(TEMPERATURE_KEYS.values())
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # Only start listening once every platform has subscribed: starting
    # replays the last advertisement Home Assistant has seen.
    entry.async_on_unload(coordinator.async_start())
    return True


async def async_unload_entry(hass: HomeAssistant, entry: SamsungBleConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
