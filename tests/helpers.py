"""The Home Assistant test helpers, from whichever package provides them.

Since 2026.11 Home Assistant publishes its test helpers as pytest-homeassistant.
For older releases pytest-homeassistant-custom-component provides the same
helpers under the same names. The test modules import them from here, so this
is the only place that knows about the two packages.
"""

from importlib.util import find_spec

if find_spec("pytest_homeassistant") is not None:
    from pytest_homeassistant.common import (
        MockConfigEntry,
        async_capture_events,
        async_fire_time_changed,
        async_test_home_assistant,
    )
    from pytest_homeassistant.components.diagnostics import (
        get_diagnostics_for_config_entry,
    )
    from pytest_homeassistant.typing import ClientSessionGenerator
else:
    from pytest_homeassistant_custom_component.common import (
        MockConfigEntry,
        async_capture_events,
        async_fire_time_changed,
        async_test_home_assistant,
    )
    from pytest_homeassistant_custom_component.components.diagnostics import (
        get_diagnostics_for_config_entry,
    )
    from pytest_homeassistant_custom_component.typing import ClientSessionGenerator

__all__ = [
    "ClientSessionGenerator",
    "MockConfigEntry",
    "async_capture_events",
    "async_fire_time_changed",
    "async_test_home_assistant",
    "get_diagnostics_for_config_entry",
]
