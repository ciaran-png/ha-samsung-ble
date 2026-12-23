"""Fixtures for the Samsung Appliances BLE tests."""

from collections.abc import Generator
from unittest.mock import patch

import pytest

# Imported before the ``hass`` fixture runs. With the helper package for the
# oldest supported release, Home Assistant's loader puts that package's own
# ``testing_config`` first on ``sys.path`` and imports ``custom_components``:
# unless ours is already in ``sys.modules``, the package's empty one wins and
# the integration is "not found".
import custom_components  # noqa: F401
from custom_components.samsung_ble.const import DOMAIN

# The logger Home Assistant reports an integration's use of its API with.
USAGE_REPORT_LOGGER = "homeassistant.helpers.frame"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: None) -> None:
    """Make ``custom_components/`` loadable in every test."""


@pytest.fixture(autouse=True)
def auto_enable_bluetooth(
    auto_enable_custom_integrations: None, enable_bluetooth: None
) -> None:
    """Set up a mocked Bluetooth integration (real manager, no real scanner).

    Depends on ``auto_enable_custom_integrations`` so the Bluetooth manager
    indexes this integration's manifest matchers when it starts.
    """


@pytest.fixture(autouse=True)
def fail_on_usage_report(caplog: pytest.LogCaptureFixture) -> Generator[None]:
    """Fail a test in which Home Assistant reports how the integration uses it.

    Home Assistant logs such a report when an integration uses something that
    is deprecated, some releases before that stops working.
    """
    yield
    reports = [
        record.getMessage()
        for when in ("setup", "call")
        for record in caplog.get_records(when)
        if record.name == USAGE_REPORT_LOGGER and DOMAIN in record.getMessage()
    ]
    assert not reports


@pytest.fixture(autouse=True)
def fast_config_flow() -> Generator[None]:
    """Remove the listening delays of the config flow.

    Tests that exercise the delays patch the constants themselves.
    """
    with (
        patch("custom_components.samsung_ble.config_flow.USER_SCAN_WINDOW", 0),
        patch("custom_components.samsung_ble.config_flow.SERIAL_TAIL_GRACE", 0),
        patch(
            "custom_components.samsung_ble.config_flow.ADVERTISEMENT_WAIT_TIMEOUT", 0
        ),
        patch("custom_components.samsung_ble.config_flow.REOPEN_WAIT_TIMEOUT", 0),
    ):
        yield
