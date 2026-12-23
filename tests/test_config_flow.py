"""Test the Samsung Appliances BLE config flow."""

import asyncio
from collections.abc import Callable, Generator
from contextlib import ExitStack, contextmanager
from datetime import timedelta
from functools import reduce
import gc
from itertools import pairwise
import json
import logging
import math
from operator import getitem
from pathlib import Path
import re
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

from bluetooth_data_tools import parse_advertisement_data_bytes
import habluetooth
from habluetooth import BaseHaRemoteScanner
from habluetooth.advertisement_tracker import ADVERTISING_TIMES_NEEDED
import pytest

from custom_components.samsung_ble.config_flow import (
    MARKS_CONFIRM_ONLY,
    VERIFY_ACTIONS,
    VERIFY_REFRIGERATOR_SETTINGS,
    SamsungBleConfigFlow,
    operated_state,
)
from custom_components.samsung_ble.const import (
    ADVERTISEMENT_WAIT_TIMEOUT,
    BASELINE_MAX_AGE,
    CONF_DEVICE_TYPE,
    CONF_SERIAL_TAIL,
    DOMAIN,
    REOPEN_WAIT_TIMEOUT,
    SERIAL_TAIL_GRACE,
    USER_SCAN_WINDOW,
    VERIFY_TIMEOUT,
)
from custom_components.samsung_ble.protocol import (
    SAMSUNG_COMPANY_ID,
    ProductGroup,
    SamsungAppliance,
    parse_421f,
)
from homeassistant.components import bluetooth
from homeassistant.components.bluetooth import (
    MONOTONIC_TIME,
    SOURCE_LOCAL,
    BluetoothServiceInfoBleak,
)
from homeassistant.config_entries import (
    SOURCE_BLUETOOTH,
    SOURCE_IGNORE,
    SOURCE_USER,
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowContext,
    ConfigFlowResult,
)
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import (
    EVENT_DATA_ENTRY_FLOW_PROGRESSED,
    FlowResultType,
    InvalidData,
    UnknownFlow,
)
from homeassistant.helpers import device_registry as dr
from homeassistant.util import dt as dt_util

from . import (
    AIR_PURIFIER_OFF,
    AIR_PURIFIER_ON,
    FRIDGE_420C,
    FRIDGE_420C_WITH_SCAN_RSP,
    FRIDGE_ADDRESS,
    FRIDGE_CELSIUS,
    FRIDGE_DOOR_OPEN,
    FRIDGE_DOOR_OPEN_WITH_SCAN_RSP,
    FRIDGE_IDLE,
    FRIDGE_IDLE_WITH_SCAN_RSP,
    FRIDGE_OTHER_LAYOUT,
    FRIDGE_OTHER_LAYOUT_LATER,
    FRIDGE_POWER_COOL,
    FRIDGE_POWER_FREEZE,
    FRIDGE_SETPOINT_36F,
    GALAXY_BUDS_4209,
    IMPOSSIBLE_LENGTH_STATUS_ARRAYS,
    OTHER_420C,
    OVEN_COOKING,
    OVEN_STANDBY,
    ROBOT_VACUUM_CLEANING,
    ROBOT_VACUUM_DOCKED,
    SAMSUNG_TV_4204,
    SCAN_RSP,
    UNRECOGNISED_STATUS_ARRAYS,
    WASHER_FINISHED,
    WASHER_RUNNING,
    load_fixture,
)
from .common import inject_service_info, make_service_info
from .helpers import MockConfigEntry, async_capture_events, async_fire_time_changed

# A check that is wrongly awaited to its end takes VERIFY_TIMEOUT of real
# time. Fail such a test early instead of making the whole run crawl.
pytestmark = pytest.mark.timeout(30)

WASHER_ADDRESS = "AA:BB:CC:00:00:20"
OVEN_ADDRESS = "AA:BB:CC:00:00:51"
TV_ADDRESS = "AA:BB:CC:00:00:04"
BUDS_ADDRESS = "AA:BB:CC:00:00:09"
UNRELATED_ADDRESS = "AA:BB:CC:00:00:06"
SILENT_ADDRESS = "AA:BB:CC:00:00:FF"
NEIGHBOR_ADDRESS = "AA:BB:CC:00:00:77"
# The company id of another manufacturer. Not Apple's: Home Assistant drops
# most Apple advertisements before an integration gets to see them.
UNRELATED_COMPANY_ID = 0x0006

# The Bluetooth proxies of a home, by the address they report as their source.
KITCHEN_PROXY = "C0:FF:EE:00:00:01"
GARAGE_PROXY = "C0:FF:EE:00:00:02"
UNKNOWN_PROXY = "C0:FF:EE:00:00:09"

MENU_OPTIONS = ["verify", "add"]


def _core_marks_confirm_only() -> bool:
    """Return whether this Home Assistant release marks a plain confirmation.

    Home Assistant is asked, not the integration: 2026.10 puts the mark into
    the context of the flow, 2026.12 still has the method that did so but it
    changes nothing.
    """
    flow = SimpleNamespace(context={}, handler=DOMAIN)
    # Where the method changes nothing it reports that it was called, for
    # which Home Assistant would have to be running.
    with patch("homeassistant.config_entries.report_usage"):
        ConfigFlow._set_confirm_only(flow)
    return flow.context == {"confirm_only": True}


CORE_MARKS_CONFIRM_ONLY = _core_marks_confirm_only()


def _status(device_type: int, version: int, *fields: int) -> bytes:
    """Build the padded status frame of an appliance without a capture."""
    return bytes([0x42, 0x1F, device_type, version, *fields]).ljust(24, b"\xff")


# A status frame whose DaDeviceType byte (0x99) is not in Samsung's table.
UNKNOWN_TYPE_STATUS = bytes.fromhex("421f9900") + b"\xff" * 20
# The smallest status frame the decoder accepts: prefix, type, version.
MINIMAL_STATUS = bytes.fromhex("421f2001")
# An identity frame whose manufacturer id is not printable ASCII.
BINARY_MN_ID_420C = FRIDGE_420C.replace(b"0AJT", b"\x00\x01\x02\x03")
# A refrigerator frame that stops inside its second record.
FRIDGE_DOOR_OPEN_TRUNCATED = FRIDGE_DOOR_OPEN[:14]
# Refrigerator frames that only carry temperature records: nothing in them
# says where a door is. The first two differ in the fridge setpoint.
FRIDGE_WITHOUT_DOOR = bytes.fromhex("421f0000020103014d220103002822").ljust(24, b"\xff")
FRIDGE_WITHOUT_DOOR_36F = bytes.fromhex("421f0000020103014c220103002822").ljust(
    24, b"\xff"
)
WINE_CELLAR_WITHOUT_DOOR = bytes.fromhex("421f8100010103013412").ljust(24, b"\xff")
WINE_CELLAR_WITHOUT_DOOR_COOLER = bytes.fromhex("421f8100010103013212").ljust(
    24, b"\xff"
)

# Laundry fields: hours, minutes, operation, Smart Control, power, percent, phase.
WASHER_A_MINUTE_LATER = _status(0x20, 1, 0x01, 0x18, 0x0F, 0x0F, 0x0F, 0x2B, 0x00)
WASHER_ALMOST_DONE = _status(0x20, 1, 0x00, 0x02, 0x0F, 0x0F, 0x0F, 0x62, 0x00)
WASHER_PAUSED = _status(0x20, 1, 0x01, 0x19, 0x05, 0x0F, 0x0F, 0x2A, 0x00)
WASHER_LOCAL_CONTROL = _status(0x20, 1, 0x01, 0x19, 0x0F, 0xF0, 0x0F, 0x2A, 0x00)
WASHER_READY = _status(0x20, 1, 0x00, 0x00, 0x00, 0x0F, 0x0F, 0x00, 0x00)
WASHER_OFF = _status(0x20, 1, 0x00, 0x00, 0x00, 0x0F, 0x05, 0x00, 0x00)
DRYER_RUNNING = _status(0x30, 1, 0x00, 0x30, 0x0F, 0x0F, 0x0F, 0x10, 0x00)
DRYER_PAUSED = _status(0x30, 1, 0x00, 0x30, 0x05, 0x0F, 0x0F, 0x10, 0x00)
# A washer dryer combo puts its main type and a sub-version before the fields.
COMBO_RUNNING = _status(0x28, 1, 0x20, 1, 0x01, 0x19, 0x0F, 0x0F, 0x0F, 0x2A, 0x00)
COMBO_A_MINUTE_LATER = _status(
    0x28, 1, 0x20, 1, 0x01, 0x18, 0x0F, 0x0F, 0x0F, 0x2B, 0x00
)
COMBO_PAUSED = _status(0x28, 1, 0x20, 1, 0x01, 0x19, 0x05, 0x0F, 0x0F, 0x2A, 0x00)
RANGE_COOKING = _status(0x50, 1, 0x02, 0x01)
RANGE_STANDBY = _status(0x50, 1, 0x01, 0x01)
MICROWAVE_COOKING = _status(0x52, 0, 0x02)
MICROWAVE_STANDBY = _status(0x52, 0, 0x01)
COOKTOP_COOKING = _status(0x53, 0, 0x02, 0x0F)
COOKTOP_STANDBY = _status(0x53, 0, 0x01, 0x0F)
COOKTOP_LOCAL_CONTROL = _status(0x53, 0, 0x02, 0xF0)
AIR_CONDITIONER_ON = _status(0x60, 0, 0x81)
AIR_CONDITIONER_OFF = _status(0x60, 0, 0x80)
ROBOT_VACUUM_RETURNING = _status(0x80, 0, 0x80, 0x00)
# Appliance types that broadcast nothing their owner can change on demand.
HOOD_STATUS = _status(0x78, 0)
WATER_PURIFIER_STATUS = _status(0x90, 0)

# For every kind of appliance that can be checked: a frame, the frame after
# somebody operated the appliance, and the instruction the user is shown.
CHECKS: dict[ProductGroup, tuple[bytes, bytes, str]] = {
    ProductGroup.REFRIGERATOR: (FRIDGE_IDLE, FRIDGE_DOOR_OPEN, "verify_refrigerator"),
    ProductGroup.LIVING: (WASHER_RUNNING, WASHER_PAUSED, "verify_laundry"),
    ProductGroup.COMPOSITE: (COMBO_RUNNING, COMBO_PAUSED, "verify_laundry"),
    ProductGroup.OVEN: (OVEN_COOKING, OVEN_STANDBY, "verify_cooking"),
    ProductGroup.MICROWAVE: (
        MICROWAVE_COOKING,
        MICROWAVE_STANDBY,
        "verify_microwave",
    ),
    ProductGroup.COOKTOP: (COOKTOP_COOKING, COOKTOP_STANDBY, "verify_cooking"),
    ProductGroup.AIR: (AIR_PURIFIER_ON, AIR_PURIFIER_OFF, "verify_air"),
    ProductGroup.ROBOT_VACUUM: (
        ROBOT_VACUUM_CLEANING,
        ROBOT_VACUUM_DOCKED,
        "verify_vacuum",
    ),
}

# What an owner can have done before the appliance is heard again: the status
# frame before, the one after, and the instruction that asked for the change.
QUICK_OWNERS = [
    pytest.param(
        FRIDGE_IDLE, FRIDGE_DOOR_OPEN, "verify_refrigerator", id="door_opened"
    ),
    pytest.param(
        FRIDGE_IDLE, FRIDGE_SETPOINT_36F, "verify_refrigerator", id="setpoint_changed"
    ),
    pytest.param(
        FRIDGE_WITHOUT_DOOR,
        FRIDGE_WITHOUT_DOOR_36F,
        VERIFY_REFRIGERATOR_SETTINGS,
        id="setpoint_changed_without_door",
    ),
    pytest.param(WASHER_RUNNING, WASHER_PAUSED, "verify_laundry", id="washer_paused"),
]

INTEGRATION = Path(__file__).parent.parent / "custom_components" / "samsung_ble"
README = INTEGRATION.parent.parent / "README.md"
STRING_FILES = [
    pytest.param(INTEGRATION / "strings.json", id="strings"),
    pytest.param(INTEGRATION / "translations" / "en.json", id="english"),
]
# What the confirmation, progress and failure texts can refer to.
PLACEHOLDERS = {"name", "address", "rssi", "scanner", "age", "seconds"}


def _ad_structure(ad_type: int, data: bytes) -> bytes:
    """Build one ``<length> <type> <data>`` advertising data structure."""
    return bytes([len(data) + 1, ad_type]) + data


def _samsung_ad(payload: bytes, company_id: int = SAMSUNG_COMPANY_ID) -> bytes:
    """Build a manufacturer specific data structure."""
    return _ad_structure(0xFF, company_id.to_bytes(2, "little") + payload)


def _raw_with_scan_response(payload: bytes) -> bytes:
    """Build the raw data an active scanner reports: ADV_IND, then SCAN_RSP."""
    # Both PDUs carry Samsung manufacturer data, so the parsed
    # manufacturer_data only keeps the scan response.
    return (
        _ad_structure(0x01, b"\x04")
        + _samsung_ad(payload)
        + _samsung_ad(SCAN_RSP)
        + _ad_structure(0x09, b"Fridge")
    )


def _placeholders(
    name: str,
    *,
    address: str = FRIDGE_ADDRESS,
    rssi: str = "-60",
    scanner: str = SOURCE_LOCAL,
    age: str = "0",
) -> dict[str, str]:
    """Return what the confirmation steps tell the user about an appliance."""
    return {
        "name": name,
        "address": address,
        "rssi": rssi,
        "scanner": scanner,
        "age": age,
        "seconds": str(VERIFY_TIMEOUT),
    }


def _label(title: str, address: str = FRIDGE_ADDRESS, rssi: int = -60) -> str:
    """Return how the picker of the user step lists an appliance."""
    return f"{title} ({rssi} dBm, {address})"


FRIDGE_LABEL = _label("Samsung Refrigerator (231A)")


def _flow_delay(name: str, value: float) -> Any:
    """Override one of the config flow delays that the tests run without."""
    return patch(f"custom_components.samsung_ble.config_flow.{name}", value)


class _FlowClock:
    """The monotonic clock the config flow reads, stopped and moved by hand."""

    def __init__(self) -> None:
        """Stop the clock at the present."""
        self.now = MONOTONIC_TIME()

    def __call__(self) -> float:
        """Return the time, as the config flow asks for it."""
        return self.now

    def ago(self, seconds: float) -> float:
        """Return the time an advertisement of that age was received at."""
        return self.now - seconds


@pytest.fixture(autouse=True)
def flow_clock() -> Generator[_FlowClock]:
    """Stop the clock by which the config flow tells how old a reading is."""
    # An advertisement that a test feeds in without a time is stamped with the
    # running clock, which is ahead of the stopped one: to the flow it was
    # received this very moment, however long the test takes. A test in which
    # the age matters says when its advertisements were received.
    clock = _FlowClock()
    with patch.object(bluetooth, "MONOTONIC_TIME", clock):
        yield clock


class _ListeningSpy:
    """How a flow waited for the advertisements of its appliance."""

    def __init__(self) -> None:
        """Initialize the spy."""
        self.listening = asyncio.Event()
        self.timeouts: list[float] = []


@contextmanager
def _spy_on_listening() -> Generator[_ListeningSpy]:
    """Observe a flow that waits for the advertisements of its appliance."""
    # The event is set just before the flow starts to wait. Whoever awaits it
    # resumes only after the flow yielded to the event loop, which it first does
    # once it waits. The timeouts are those of every waiting period, in the
    # order they began. A wait for something that is known already is none.
    spy = _ListeningSpy()
    wait = SamsungBleConfigFlow._async_wait

    def _wait(
        flow: SamsungBleConfigFlow, done: Callable[[], bool], timeout: float
    ) -> Any:
        if not done():
            spy.timeouts.append(timeout)
            spy.listening.set()
        return wait(flow, done, timeout)

    with patch.object(SamsungBleConfigFlow, "_async_wait", _wait):
        yield spy


@pytest.fixture
def listeners(hass: HomeAssistant) -> Generator[list[MagicMock]]:
    """Record how every Bluetooth callback that gets registered is removed."""
    # In the order they were registered: a flow registers one when it has found
    # its appliance, the picker one while it scans, and a config entry that is
    # set up registers its own.
    manager_class = type(habluetooth.get_manager())
    register_callback = manager_class.async_register_callback
    cancels: list[MagicMock] = []

    def _register(*args: Any, **kwargs: Any) -> MagicMock:
        cancel = MagicMock(side_effect=register_callback(*args, **kwargs))
        cancels.append(cancel)
        return cancel

    with patch.object(manager_class, "async_register_callback", _register):
        yield cancels


class _ScanSpy:
    """What the user step did with its advertisement listener."""

    def __init__(self) -> None:
        """Initialize the spy."""
        self.listening = asyncio.Event()
        self.cancels: list[MagicMock] = []


@contextmanager
def _spy_on_scan() -> Generator[_ScanSpy]:
    """Observe the advertisement listener of the user step."""
    spy = _ScanSpy()
    register_callback = bluetooth.async_register_callback

    def _register(*args: Any, **kwargs: Any) -> MagicMock:
        cancel = MagicMock(side_effect=register_callback(*args, **kwargs))
        spy.cancels.append(cancel)
        spy.listening.set()
        return cancel

    with patch.object(bluetooth, "async_register_callback", _register):
        yield spy


class _FakeScanner(BaseHaRemoteScanner):
    """A remote scanner, such as a Bluetooth proxy, that is fed by hand."""

    def hear(
        self,
        payload: bytes,
        *,
        rssi: int,
        address: str = FRIDGE_ADDRESS,
        seconds_ago: float = 0,
    ) -> None:
        """Report an advertisement this scanner received."""
        self._async_on_advertisement(
            address,
            rssi,
            None,
            [],
            {},
            {SAMSUNG_COMPANY_ID: payload},
            None,
            {},
            # The clock of the config flow, so that the age is an exact one.
            bluetooth.MONOTONIC_TIME() - seconds_ago,
        )

    def hear_regularly(self, *, rssi: int, until_seconds_ago: float) -> None:
        """Report the alternating frames of the refrigerator, heard for a while."""
        # Enough advertisements for Home Assistant to learn how often the
        # appliance advertises: that is how it notices a scanner losing it.
        for remaining in range(ADVERTISING_TIMES_NEEDED + 4, 0, -1):
            self.hear(
                FRIDGE_IDLE if remaining % 2 else FRIDGE_420C,
                rssi=rssi,
                seconds_ago=until_seconds_ago + remaining * 0.3,
            )


type AddScanner = Callable[[str, str], _FakeScanner]


@pytest.fixture
def add_scanner(hass: HomeAssistant) -> Generator[AddScanner]:
    """Return a function that registers a remote scanner with Home Assistant."""
    with ExitStack() as stack:

        def _add(source: str, adapter: str) -> _FakeScanner:
            scanner = _FakeScanner(source, adapter, None, False)
            stack.callback(scanner.async_setup())
            stack.callback(bluetooth.async_register_scanner(hass, scanner))
            return scanner

        yield _add


def _service_info_without_reception(payload: bytes, address: str) -> Any:
    """Build a stand-in for an advertisement that says nothing about reception."""
    # Home Assistant always reports a signal strength, a source and the time of
    # reception; the flow nevertheless copes with all three missing.
    return SimpleNamespace(
        address=address,
        manufacturer_data={SAMSUNG_COMPANY_ID: payload},
        raw=None,
        rssi=None,
        source=None,
        time=None,
    )


async def _async_wait_for(event: asyncio.Event) -> None:
    """Wait for an event that the flow under test is about to set."""
    async with asyncio.timeout(5):
        await event.wait()


def _async_elapse(hass: HomeAssistant, seconds: float) -> None:
    """Fire the timers that are due within the given number of seconds."""
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))


def _flows(hass: HomeAssistant) -> list[ConfigFlowResult]:
    """Return the flows of the integration that wait for the user."""
    return hass.config_entries.flow.async_progress_by_handler(DOMAIN)


def _step_id(hass: HomeAssistant, flow_id: str) -> str:
    """Return the step a flow is at."""
    return hass.config_entries.flow.async_get(flow_id)["step_id"]


def _choices(result: ConfigFlowResult) -> dict[str, str]:
    """Return the appliances offered by the picker of the user step."""
    schema = result["data_schema"]
    assert schema is not None
    assert list(schema.schema) == [CONF_ADDRESS]
    return schema.schema[CONF_ADDRESS].container


def _errors(caplog: pytest.LogCaptureFixture) -> list[str]:
    """Return everything that was logged as an error or worse."""
    # Tasks and exceptions nobody looked after are only reported once they are
    # garbage collected.
    gc.collect()
    return [
        f"{record.name}: {record.getMessage()}"
        for record in caplog.records
        if record.levelno >= logging.ERROR
    ]


async def _async_settle(hass: HomeAssistant) -> None:
    """Let the discovery flows that advertisements started run to their form."""
    # A flow that gives up waiting for more advertisements is, for one iteration
    # of the event loop, a task that is being cancelled by its timeout, and
    # async_block_till_done does not wait for such tasks. The second pass
    # waits for a flow the first one skipped.
    await hass.async_block_till_done(wait_background_tasks=True)
    await hass.async_block_till_done(wait_background_tasks=True)


async def _async_yield() -> None:
    """Run the event loop long enough for a listening flow to react."""
    # A listener is called while its advertisement is injected. A check that
    # the advertisement completes ends on the next iteration of the event loop,
    # and the flow moves on in the one after that.
    for _ in range(5):
        await asyncio.sleep(0)


async def _async_inject(
    hass: HomeAssistant, payload: bytes | None, **kwargs: Any
) -> None:
    """Inject an advertisement and let the discovery it triggers settle."""
    inject_service_info(hass, make_service_info(payload, **kwargs))
    await _async_settle(hass)


async def _async_deliver(
    hass: HomeAssistant, *payloads: bytes | None, **kwargs: Any
) -> None:
    """Broadcast advertisements while a flow listens for them."""
    # async_block_till_done is of no use during an ownership check: the check
    # is a background task, which it does not wait for, and waiting for the
    # background tasks as well would last until the check ends.
    for payload in payloads:
        inject_service_info(hass, make_service_info(payload, **kwargs))
        await _async_yield()


async def _async_start_discovery(
    hass: HomeAssistant, payload: bytes | None, **kwargs: Any
) -> ConfigFlowResult:
    """Start a Bluetooth discovery flow for one advertisement."""
    return await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_BLUETOOTH},
        data=make_service_info(payload, **kwargs),
    )


async def _async_start_user_flow(hass: HomeAssistant) -> ConfigFlowResult:
    """Start a flow from the integrations page."""
    return await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )


async def _async_show(hass: HomeAssistant, flow_id: str) -> ConfigFlowResult:
    """Return what a flow shows when the user opens or refreshes it."""
    return await hass.config_entries.flow.async_configure(flow_id)


async def _async_choose(
    hass: HomeAssistant, flow_id: str, option: str
) -> ConfigFlowResult:
    """Choose an option of the menu a flow shows."""
    return await hass.config_entries.flow.async_configure(
        flow_id, user_input={"next_step_id": option}
    )


async def _async_add(hass: HomeAssistant, flow_id: str) -> ConfigFlowResult:
    """Choose to add the appliance without a check and let its entry set up."""
    result = await _async_choose(hass, flow_id, "add")
    await hass.async_block_till_done()
    return result


async def _async_confirm(hass: HomeAssistant, flow_id: str) -> ConfigFlowResult:
    """Submit the confirmation form and let the new entry set up."""
    result = await hass.config_entries.flow.async_configure(flow_id, user_input={})
    await hass.async_block_till_done()
    return result


async def _async_close(hass: HomeAssistant, flow_id: str) -> None:
    """Close a flow, as dismissing its dialog does."""
    hass.config_entries.flow.async_abort(flow_id)
    await _async_settle(hass)


async def _async_start_check(hass: HomeAssistant, flow_id: str) -> ConfigFlowResult:
    """Choose the ownership check in a menu and wait until it has begun."""
    with _spy_on_listening() as spy:
        result = await _async_choose(hass, flow_id, "verify")
        await _async_wait_for(spy.listening)
    assert spy.timeouts == [VERIFY_TIMEOUT]
    return result


def _flow(hass: HomeAssistant, flow_id: str) -> SamsungBleConfigFlow:
    """Return a flow that is in progress."""
    return hass.config_entries.flow._progress[flow_id]


def _check_task(hass: HomeAssistant, flow_id: str) -> asyncio.Task[bool]:
    """Return the task of the ownership check a flow is running."""
    task = hass.config_entries.flow._progress[flow_id].async_get_progress_task()
    assert task is not None
    return task


async def _async_outcome(check: asyncio.Task[bool]) -> bool:
    """Return whether a check that is about to end saw the appliance operated."""
    async with asyncio.timeout(5):
        return await check


async def _async_finish_check(
    hass: HomeAssistant, flow_id: str, check: asyncio.Task[bool]
) -> ConfigFlowResult:
    """Assert that a check saw the appliance operated and let the flow add it."""
    assert await _async_outcome(check) is True
    await hass.async_block_till_done()
    assert _step_id(hass, flow_id) == "verified"
    result = await _async_show(hass, flow_id)
    await hass.async_block_till_done()
    return result


async def _async_time_out(
    hass: HomeAssistant, flow_id: str, check: asyncio.Task[bool]
) -> ConfigFlowResult:
    """Assert that a check still waits, let it run out and return the menu."""
    assert not check.done()
    assert _step_id(hass, flow_id) == "verify"
    _async_elapse(hass, VERIFY_TIMEOUT)
    assert await _async_outcome(check) is False
    await _async_settle(hass)
    assert _step_id(hass, flow_id) == "verify_failed"
    return await _async_show(hass, flow_id)


def _assert_menu(
    result: ConfigFlowResult, step_id: str, placeholders: dict[str, str]
) -> None:
    """Assert that a flow offers the check and adding the appliance at once."""
    assert result["type"] is FlowResultType.MENU
    assert result["step_id"] == step_id
    assert result["menu_options"] == MENU_OPTIONS
    assert result["description_placeholders"] == placeholders
    assert not result.get("errors")


def _assert_confirm_form(
    result: ConfigFlowResult, placeholders: dict[str, str]
) -> None:
    """Assert that a flow only asks to confirm, without offering a check."""
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "bluetooth_confirm"
    assert result["description_placeholders"] == placeholders
    assert result.get("data_schema") is None
    assert result.get("menu_options") is None
    assert not result.get("errors")


def _assert_marked_confirm_only(context: ConfigFlowContext) -> None:
    """Assert that a flow is marked as a plain confirmation, where that exists."""
    assert context.get("confirm_only", False) is CORE_MARKS_CONFIRM_ONLY


def _assert_progress(
    result: ConfigFlowResult, progress_action: str, placeholders: dict[str, str]
) -> None:
    """Assert that a flow asks the user to operate the appliance."""
    assert result["type"] is FlowResultType.SHOW_PROGRESS
    assert result["step_id"] == "verify"
    assert result["progress_action"] == progress_action
    assert result["description_placeholders"] == placeholders


def _assert_entry(
    result: ConfigFlowResult,
    *,
    title: str,
    device_type: int | None,
    serial_tail: str | None,
    address: str = FRIDGE_ADDRESS,
    source: str = SOURCE_BLUETOOTH,
) -> ConfigEntry:
    """Assert that a flow ended with the loaded config entry of an appliance."""
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == title
    assert result["data"] == {
        CONF_DEVICE_TYPE: device_type,
        CONF_SERIAL_TAIL: serial_tail,
    }
    assert result["context"]["unique_id"] == address
    entry = result["result"]
    assert entry.unique_id == address
    assert entry.title == title
    assert entry.source == source
    assert entry.version == 1
    assert entry.minor_version == 1
    assert entry.state is ConfigEntryState.LOADED
    return entry


def _mock_entry(address: str, **kwargs: Any) -> MockConfigEntry:
    """Build the config entry of an appliance that was set up earlier."""
    return MockConfigEntry(
        domain=DOMAIN,
        unique_id=address,
        title="Samsung Oven",
        data={CONF_DEVICE_TYPE: 0x51, CONF_SERIAL_TAIL: None},
        **kwargs,
    )


def _operated(*payloads: bytes) -> Any:
    """Return what the check compares after an appliance sent some frames."""
    appliance = SamsungAppliance()
    for payload in payloads:
        assert appliance.update(payload) is not None
    return operated_state(appliance)


# --- Discovery: what is offered ------------------------------------------------


@pytest.mark.parametrize(
    ("payload", "title", "device_type", "serial_tail"),
    [
        pytest.param(
            FRIDGE_IDLE_WITH_SCAN_RSP,
            "Samsung Refrigerator (231A)",
            0x00,
            "231A",
            id="fridge_with_scan_response",
        ),
        pytest.param(
            FRIDGE_DOOR_OPEN_WITH_SCAN_RSP,
            "Samsung Refrigerator (231A)",
            0x00,
            "231A",
            id="fridge_door_open_with_scan_response",
        ),
        pytest.param(FRIDGE_IDLE, "Samsung Refrigerator", 0x00, None, id="fridge"),
        pytest.param(WASHER_RUNNING, "Samsung Washer", 0x20, None, id="washer"),
        pytest.param(
            WASHER_RUNNING + SCAN_RSP,
            "Samsung Washer (231A)",
            0x20,
            "231A",
            id="washer_with_scan_response",
        ),
        pytest.param(
            COMBO_RUNNING, "Samsung Washer Dryer Combo", 0x28, None, id="combo"
        ),
        pytest.param(OVEN_COOKING, "Samsung Oven", 0x51, None, id="oven"),
        pytest.param(
            MICROWAVE_COOKING, "Samsung Microwave", 0x52, None, id="microwave"
        ),
        pytest.param(COOKTOP_COOKING, "Samsung Cooktop", 0x53, None, id="cooktop"),
        pytest.param(AIR_PURIFIER_ON, "Samsung Air Purifier", 0x70, None, id="air"),
        pytest.param(
            ROBOT_VACUUM_DOCKED, "Samsung Robot Vacuum", 0x80, None, id="vacuum"
        ),
        pytest.param(MINIMAL_STATUS, "Samsung Washer", 0x20, None, id="minimal"),
        pytest.param(
            FRIDGE_IDLE + bytes(8),
            "Samsung Refrigerator",
            0x00,
            None,
            id="fridge_with_empty_scan_response",
        ),
    ],
)
async def test_bluetooth_discovery_from_status_frame(
    hass: HomeAssistant,
    payload: bytes,
    title: str,
    device_type: int,
    serial_tail: str | None,
) -> None:
    """Test discovery from a status frame, which names the appliance at once."""
    result = await _async_start_discovery(hass, payload)

    _assert_menu(result, "bluetooth_confirm", _placeholders(title))

    flows = _flows(hass)
    assert len(flows) == 1
    assert flows[0]["flow_id"] == result["flow_id"]
    assert flows[0]["step_id"] == "bluetooth_confirm"
    context = flows[0]["context"]
    assert context["source"] == SOURCE_BLUETOOTH
    assert context["unique_id"] == FRIDGE_ADDRESS
    assert context["title_placeholders"] == {"name": title}
    # A menu is a choice, not a confirmation that could be skipped.
    assert "confirm_only" not in context

    result = await _async_add(hass, result["flow_id"])

    entry = _assert_entry(
        result, title=title, device_type=device_type, serial_tail=serial_tail
    )
    assert hass.config_entries.async_entries(DOMAIN) == [entry]
    assert _flows(hass) == []


@pytest.mark.parametrize(
    ("payload", "title", "device_type", "serial_tail"),
    [
        pytest.param(HOOD_STATUS, "Samsung Hood", 0x78, None, id="hood"),
        pytest.param(
            HOOD_STATUS + SCAN_RSP,
            "Samsung Hood (231A)",
            0x78,
            "231A",
            id="hood_with_scan_response",
        ),
        pytest.param(
            WATER_PURIFIER_STATUS,
            "Samsung Water Purifier",
            0x90,
            None,
            id="water_purifier",
        ),
        pytest.param(
            UNKNOWN_TYPE_STATUS, "Samsung Appliance", 0x99, None, id="unknown_type"
        ),
    ],
)
async def test_bluetooth_discovery_of_type_without_check(
    hass: HomeAssistant,
    payload: bytes,
    title: str,
    device_type: int,
    serial_tail: str | None,
) -> None:
    """Test an appliance type that broadcasts nothing its owner can change."""
    result = await _async_start_discovery(hass, payload)

    _assert_confirm_form(result, _placeholders(title))
    flows = _flows(hass)
    assert len(flows) == 1
    assert flows[0]["step_id"] == "bluetooth_confirm"
    assert flows[0]["context"]["unique_id"] == FRIDGE_ADDRESS
    assert flows[0]["context"]["title_placeholders"] == {"name": title}
    _assert_marked_confirm_only(flows[0]["context"])

    result = await _async_confirm(hass, result["flow_id"])

    entry = _assert_entry(
        result, title=title, device_type=device_type, serial_tail=serial_tail
    )
    assert hass.config_entries.async_entries(DOMAIN) == [entry]
    assert _flows(hass) == []


def test_flow_knows_whether_confirmations_are_marked() -> None:
    """Test the flow reading the installed Home Assistant release correctly."""
    assert MARKS_CONFIRM_ONLY is CORE_MARKS_CONFIRM_ONLY


@pytest.mark.parametrize("marks", [True, False], ids=["with_mark", "without_mark"])
async def test_plain_confirmation_is_marked_only_where_mark_exists(
    hass: HomeAssistant, marks: bool
) -> None:
    """Test the flow not calling what later releases deprecated and ignore."""
    with (
        patch("custom_components.samsung_ble.config_flow.MARKS_CONFIRM_ONLY", marks),
        patch.object(SamsungBleConfigFlow, "_set_confirm_only", autospec=True) as mark,
    ):
        result = await _async_start_discovery(hass, HOOD_STATUS)

    _assert_confirm_form(result, _placeholders("Samsung Hood"))
    assert mark.call_count == int(marks)


@pytest.mark.parametrize(
    ("payload", "title", "serial_tail"),
    [
        pytest.param(FRIDGE_420C, "Samsung Appliance", None, id="identity"),
        pytest.param(
            FRIDGE_420C_WITH_SCAN_RSP,
            "Samsung Appliance (231A)",
            "231A",
            id="identity_with_scan_response",
        ),
    ],
)
async def test_bluetooth_discovery_from_identity_frame_times_out(
    hass: HomeAssistant, payload: bytes, title: str, serial_tail: str | None
) -> None:
    """Test discovery from an identity frame when no status frame follows."""
    result = await _async_start_discovery(hass, payload)

    # Without a status frame nobody knows what the user could operate.
    _assert_confirm_form(result, _placeholders(title))
    context = _flows(hass)[0]["context"]
    assert context["title_placeholders"] == {"name": title}
    _assert_marked_confirm_only(context)

    result = await _async_confirm(hass, result["flow_id"])

    _assert_entry(result, title=title, device_type=None, serial_tail=serial_tail)


@pytest.mark.parametrize(
    "option", ["verified", "verify_failed", "bluetooth_confirm", "user", "bluetooth"]
)
async def test_menu_only_offers_check_and_add(hass: HomeAssistant, option: str) -> None:
    """Test the menu not leading anywhere but to the check and to adding."""
    result = await _async_start_discovery(hass, FRIDGE_IDLE)
    _assert_menu(result, "bluetooth_confirm", _placeholders("Samsung Refrigerator"))

    with pytest.raises(InvalidData):
        await _async_choose(hass, result["flow_id"], option)

    assert _step_id(hass, result["flow_id"]) == "bluetooth_confirm"
    assert hass.config_entries.async_entries(DOMAIN) == []


async def test_menu_is_shown_again_when_reopened(hass: HomeAssistant) -> None:
    """Test a discovery that is opened without choosing anything."""
    result = await _async_start_discovery(hass, FRIDGE_IDLE_WITH_SCAN_RSP)
    flow_id = result["flow_id"]

    reopened = await _async_show(hass, flow_id)

    _assert_menu(
        reopened, "bluetooth_confirm", _placeholders("Samsung Refrigerator (231A)")
    )
    assert reopened["flow_id"] == flow_id
    assert hass.config_entries.async_entries(DOMAIN) == []


# --- Discovery: how the appliance is received ----------------------------------


async def test_confirm_names_scanner_that_hears_appliance(
    hass: HomeAssistant, add_scanner: AddScanner
) -> None:
    """Test the menu naming the scanner instead of its address."""
    kitchen = add_scanner(KITCHEN_PROXY, "Kitchen proxy")
    assert kitchen.name == f"Kitchen proxy ({KITCHEN_PROXY})"

    kitchen.hear(FRIDGE_IDLE, rssi=-72)
    await _async_settle(hass)

    flows = _flows(hass)
    assert len(flows) == 1
    result = await _async_show(hass, flows[0]["flow_id"])
    _assert_menu(
        result,
        "bluetooth_confirm",
        _placeholders("Samsung Refrigerator", rssi="-72", scanner=kitchen.name),
    )


@pytest.mark.parametrize(
    ("kitchen_rssi", "garage_rssi", "strongest", "rssi"),
    [
        pytest.param(-80, -50, "Garage proxy", "-50", id="heard_weaker_first"),
        pytest.param(-50, -80, "Kitchen proxy", "-50", id="heard_stronger_first"),
        # Home Assistant only changes scanners for a clearly stronger signal.
        pytest.param(-91, -90, "Kitchen proxy", "-91", id="almost_equal"),
    ],
)
async def test_confirm_shows_scanner_home_assistant_uses(
    hass: HomeAssistant,
    add_scanner: AddScanner,
    kitchen_rssi: int,
    garage_rssi: int,
    strongest: str,
    rssi: str,
) -> None:
    """Test two scanners hearing the appliance: the one in use is shown."""
    kitchen = add_scanner(KITCHEN_PROXY, "Kitchen proxy")
    garage = add_scanner(GARAGE_PROXY, "Garage proxy")

    kitchen.hear(FRIDGE_IDLE, rssi=kitchen_rssi)
    garage.hear(FRIDGE_IDLE, rssi=garage_rssi)
    await _async_settle(hass)

    flows = _flows(hass)
    assert len(flows) == 1
    result = await _async_show(hass, flows[0]["flow_id"])
    scanner = {scanner.adapter: scanner for scanner in (kitchen, garage)}[strongest]
    _assert_menu(
        result,
        "bluetooth_confirm",
        _placeholders("Samsung Refrigerator", rssi=rssi, scanner=scanner.name),
    )


async def test_confirm_does_not_show_scanner_that_stopped_hearing(
    hass: HomeAssistant, add_scanner: AddScanner
) -> None:
    """Test a scanner that heard the appliance well until two minutes ago."""
    kitchen = add_scanner(KITCHEN_PROXY, "Kitchen proxy")
    garage = add_scanner(GARAGE_PROXY, "Garage proxy")
    kitchen.hear_regularly(rssi=-48, until_seconds_ago=120)
    # A status frame: the discovery may only get to see the last advertisement,
    # depending on how soon Home Assistant has loaded what the flow needs.
    garage.hear(FRIDGE_IDLE, rssi=-93)
    await _async_settle(hass)
    # The kitchen proxy goes on listing the appliance with its last reading,
    # which is the strongest one by far.
    assert {
        device.scanner.name: device.advertisement.rssi
        for device in bluetooth.async_scanner_devices_by_address(
            hass, FRIDGE_ADDRESS, connectable=False
        )
    } == {kitchen.name: -48, garage.name: -93}

    flows = _flows(hass)
    assert len(flows) == 1
    result = await _async_show(hass, flows[0]["flow_id"])

    _assert_menu(
        result,
        "bluetooth_confirm",
        _placeholders("Samsung Refrigerator", rssi="-93", scanner=garage.name),
    )


@pytest.mark.parametrize("source", [SOURCE_LOCAL, UNKNOWN_PROXY])
async def test_confirm_falls_back_to_source_of_advertisement(
    hass: HomeAssistant, add_scanner: AddScanner, source: str
) -> None:
    """Test an appliance that no registered scanner has in its list."""
    # A scanner that only hears something else does not count.
    kitchen = add_scanner(KITCHEN_PROXY, "Kitchen proxy")
    kitchen.hear(WASHER_RUNNING, rssi=-40, address=WASHER_ADDRESS)
    await _async_settle(hass)

    result = await _async_start_discovery(hass, FRIDGE_IDLE, rssi=-71, source=source)

    _assert_menu(
        result,
        "bluetooth_confirm",
        _placeholders("Samsung Refrigerator", rssi="-71", scanner=source),
    )


async def test_confirm_form_shows_reception(
    hass: HomeAssistant, add_scanner: AddScanner
) -> None:
    """Test the plain confirmation showing who hears the appliance as well."""
    garage = add_scanner(GARAGE_PROXY, "Garage proxy")

    garage.hear(HOOD_STATUS, rssi=-88)
    await _async_settle(hass)

    flows = _flows(hass)
    assert len(flows) == 1
    result = await _async_show(hass, flows[0]["flow_id"])
    _assert_confirm_form(
        result, _placeholders("Samsung Hood", rssi="-88", scanner=garage.name)
    )


@pytest.mark.parametrize(
    ("seconds_ago", "age"),
    [
        pytest.param(0, "0", id="now"),
        pytest.param(0.9, "0", id="within_the_second"),
        pytest.param(1, "1", id="a_second"),
        pytest.param(59.9, "59", id="almost_a_minute"),
        pytest.param(300, "300", id="five_minutes"),
        pytest.param(86400, "86400", id="a_day"),
        # A reading stamped by a clock that is ahead of the one the flow reads.
        pytest.param(-0.004, "0", id="clock_of_scanner_a_tick_ahead"),
        pytest.param(-2.5, "0", id="clock_of_scanner_seconds_ahead"),
    ],
)
@pytest.mark.parametrize(
    ("payload", "title", "result_type"),
    [
        pytest.param(
            FRIDGE_IDLE, "Samsung Refrigerator", FlowResultType.MENU, id="menu"
        ),
        pytest.param(HOOD_STATUS, "Samsung Hood", FlowResultType.FORM, id="form"),
    ],
)
async def test_confirm_shows_age_of_reading(
    hass: HomeAssistant,
    flow_clock: _FlowClock,
    payload: bytes,
    title: str,
    result_type: FlowResultType,
    seconds_ago: float,
    age: str,
) -> None:
    """Test the confirmation telling how long ago the appliance was heard."""
    await _async_inject(
        hass, payload, rssi=-71, monotonic_time=flow_clock.ago(seconds_ago)
    )

    flows = _flows(hass)
    assert len(flows) == 1
    result = await _async_show(hass, flows[0]["flow_id"])

    assert result["type"] is result_type
    assert result["step_id"] == "bluetooth_confirm"
    assert result["description_placeholders"] == _placeholders(
        title, rssi="-71", age=age
    )


async def test_reading_ages_until_appliance_is_heard_again(
    hass: HomeAssistant, flow_clock: _FlowClock
) -> None:
    """Test a discovery that is opened while the appliance is silent."""
    await _async_inject(hass, FRIDGE_IDLE, monotonic_time=flow_clock.ago(2))
    flow_id = _flows(hass)[0]["flow_id"]
    result = await _async_show(hass, flow_id)
    _assert_menu(
        result, "bluetooth_confirm", _placeholders("Samsung Refrigerator", age="2")
    )

    # Home Assistant goes on remembering the last advertisement.
    flow_clock.now += 298
    result = await _async_show(hass, flow_id)
    _assert_menu(
        result, "bluetooth_confirm", _placeholders("Samsung Refrigerator", age="300")
    )

    await _async_inject(hass, FRIDGE_420C, rssi=-64, monotonic_time=flow_clock.now)
    result = await _async_show(hass, flow_id)
    _assert_menu(
        result,
        "bluetooth_confirm",
        _placeholders("Samsung Refrigerator", rssi="-64", age="0"),
    )


async def test_confirm_shows_age_of_discovery_once_appliance_is_forgotten(
    hass: HomeAssistant, flow_clock: _FlowClock
) -> None:
    """Test a discovery of which Home Assistant remembers no advertisement."""
    result = await _async_start_discovery(
        hass, FRIDGE_IDLE, rssi=-71, monotonic_time=flow_clock.ago(1)
    )
    flow_id = result["flow_id"]
    _assert_menu(
        result,
        "bluetooth_confirm",
        _placeholders("Samsung Refrigerator", rssi="-71", age="1"),
    )
    assert (
        bluetooth.async_last_service_info(hass, FRIDGE_ADDRESS, connectable=False)
        is None
    )

    # All the flow can show is what it heard itself, however long ago.
    flow_clock.now += 3600
    result = await _async_show(hass, flow_id)

    _assert_menu(
        result,
        "bluetooth_confirm",
        _placeholders("Samsung Refrigerator", rssi="-71", age="3601"),
    )


async def test_confirm_shows_age_of_reading_home_assistant_holds_on_to(
    hass: HomeAssistant, add_scanner: AddScanner
) -> None:
    """Test a scanner that heard the appliance once, well, three minutes ago."""
    kitchen = add_scanner(KITCHEN_PROXY, "Kitchen proxy")
    garage = add_scanner(GARAGE_PROXY, "Garage proxy")
    kitchen.hear(FRIDGE_IDLE, rssi=-48, seconds_ago=180)
    garage.hear(FRIDGE_420C, rssi=-93, seconds_ago=0.3)
    garage.hear(FRIDGE_IDLE, rssi=-93)
    await _async_settle(hass)
    # One advertisement does not tell Home Assistant how often the appliance
    # sends them, so it does not miss the ones the kitchen proxy should have
    # reported since and goes on using its reading instead of the weaker one.
    last = bluetooth.async_last_service_info(hass, FRIDGE_ADDRESS, connectable=False)
    assert last is not None
    assert (last.source, last.rssi) == (KITCHEN_PROXY, -48)

    flows = _flows(hass)
    assert len(flows) == 1
    result = await _async_show(hass, flows[0]["flow_id"])

    # The age is what tells this reading from a current one.
    _assert_menu(
        result,
        "bluetooth_confirm",
        _placeholders(
            "Samsung Refrigerator", rssi="-48", scanner=kitchen.name, age="180"
        ),
    )


async def test_reception_is_read_again_for_every_step(
    hass: HomeAssistant, add_scanner: AddScanner
) -> None:
    """Test a scanner that hears the appliance better after its discovery."""
    kitchen = add_scanner(KITCHEN_PROXY, "Kitchen proxy")
    garage = add_scanner(GARAGE_PROXY, "Garage proxy")
    kitchen.hear(FRIDGE_IDLE, rssi=-80)
    await _async_settle(hass)
    flow_id = _flows(hass)[0]["flow_id"]
    result = await _async_show(hass, flow_id)
    _assert_menu(
        result,
        "bluetooth_confirm",
        _placeholders("Samsung Refrigerator", rssi="-80", scanner=kitchen.name),
    )

    garage.hear(FRIDGE_420C, rssi=-50)
    await _async_settle(hass)
    closer = _placeholders("Samsung Refrigerator", rssi="-50", scanner=garage.name)

    result = await _async_start_check(hass, flow_id)
    _assert_progress(result, "verify_refrigerator", closer)

    result = await _async_time_out(hass, flow_id, _check_task(hass, flow_id))
    _assert_menu(result, "verify_failed", closer)


async def test_check_shows_reception_from_its_start(
    hass: HomeAssistant, flow_clock: _FlowClock
) -> None:
    """Test the reception changing while the check waits for the appliance."""
    progressed = async_capture_events(hass, EVENT_DATA_ENTRY_FLOW_PROGRESSED)
    await _async_inject(hass, FRIDGE_IDLE, rssi=-60, monotonic_time=flow_clock.ago(4))
    flow_id = _flows(hass)[0]["flow_id"]
    shown = _placeholders("Samsung Refrigerator", rssi="-60", age="4")

    result = await _async_start_check(hass, flow_id)
    _assert_progress(result, "verify_refrigerator", shown)
    check = _check_task(hass, flow_id)

    # Half a minute later the reading from the start is that much older.
    flow_clock.now += 30
    result = await _async_show(hass, flow_id)
    _assert_progress(result, "verify_refrigerator", shown)

    # The appliance is heard again, not as well as before.
    await _async_deliver(
        hass, FRIDGE_420C, FRIDGE_IDLE, rssi=-67, monotonic_time=flow_clock.ago(2)
    )
    last = bluetooth.async_last_service_info(hass, FRIDGE_ADDRESS, connectable=False)
    assert last is not None
    assert last.rssi == -67
    result = await _async_show(hass, flow_id)

    # Asking for the step again does not look like a change of the flow, which
    # the frontend would answer by asking once more.
    _assert_progress(result, "verify_refrigerator", shown)
    assert progressed == []

    # Once the check is over, the reception is the current one again.
    result = await _async_time_out(hass, flow_id, check)
    _assert_menu(
        result,
        "verify_failed",
        _placeholders("Samsung Refrigerator", rssi="-67", age="2"),
    )


# --- The ownership check: passing ----------------------------------------------


def test_every_group_is_either_checked_or_confirmed() -> None:
    """Test the table of the tests covering every kind of appliance."""
    assert set(CHECKS) == set(ProductGroup) - {ProductGroup.OTHER}
    assert {group: check[2] for group, check in CHECKS.items()} == VERIFY_ACTIONS
    assert ProductGroup.OTHER not in VERIFY_ACTIONS


async def test_check_adds_appliance_once_it_was_operated(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture, listeners: list[MagicMock]
) -> None:
    """Test the whole check of a refrigerator, step by step."""
    progressed = async_capture_events(hass, EVENT_DATA_ENTRY_FLOW_PROGRESSED)
    result = await _async_start_discovery(hass, FRIDGE_IDLE_WITH_SCAN_RSP)
    flow_id = result["flow_id"]
    shown = _placeholders("Samsung Refrigerator (231A)")
    _assert_menu(result, "bluetooth_confirm", shown)
    # The flow has followed the appliance since it found it.
    assert len(listeners) == 1

    result = await _async_start_check(hass, flow_id)

    _assert_progress(result, "verify_refrigerator", shown)
    assert result["flow_id"] == flow_id
    assert "progress_task" not in result
    check = _check_task(hass, flow_id)
    assert not check.done()
    # The check hears the appliance through the listener of the flow.
    assert len(listeners) == 1
    listeners[0].assert_not_called()
    assert _flows(hass)[0]["step_id"] == "verify"

    # A status frame that shows the appliance as it was found proves nothing.
    await _async_deliver(hass, FRIDGE_IDLE)
    assert not check.done()

    # Asking again, as the frontend does when it is reloaded, changes nothing.
    with _spy_on_listening() as spy:
        result = await _async_show(hass, flow_id)
        await _async_yield()
    _assert_progress(result, "verify_refrigerator", shown)
    assert spy.timeouts == []
    assert _check_task(hass, flow_id) is check
    assert len(listeners) == 1
    assert progressed == []

    await _async_deliver(hass, FRIDGE_DOOR_OPEN)

    assert await _async_outcome(check) is True
    await hass.async_block_till_done()
    # The check is over and has left nothing behind. The flow is not, and
    # goes on listening.
    assert _flow(hass, flow_id)._waiters == []
    listeners[0].assert_not_called()
    # The frontend is told to ask the flow for its next step.
    assert [event.data for event in progressed] == [
        {"handler": DOMAIN, "flow_id": flow_id, "refresh": True}
    ]
    step = hass.config_entries.flow._progress[flow_id].cur_step
    assert step is not None
    assert step["type"] is FlowResultType.SHOW_PROGRESS_DONE
    assert step["step_id"] == "verified"
    assert hass.config_entries.async_entries(DOMAIN) == []

    result = await _async_show(hass, flow_id)
    await hass.async_block_till_done()

    entry = _assert_entry(
        result,
        title="Samsung Refrigerator (231A)",
        device_type=0x00,
        serial_tail="231A",
    )
    assert hass.config_entries.async_entries(DOMAIN) == [entry]
    assert _flows(hass) == []
    # The flow stopped listening when it ended.
    listeners[0].assert_called_once_with()
    assert _errors(caplog) == []


@pytest.mark.parametrize("group", CHECKS, ids=lambda group: group.value)
async def test_check_instructs_and_passes_for_every_group(
    hass: HomeAssistant, group: ProductGroup
) -> None:
    """Test each kind of appliance: its instruction and what counts as operated."""
    before, after, progress_action = CHECKS[group]
    status = parse_421f(before)
    assert status is not None
    assert status.product_group is group
    result = await _async_start_discovery(hass, before)
    flow_id = result["flow_id"]
    assert result["type"] is FlowResultType.MENU
    shown = result["description_placeholders"]
    assert shown is not None

    result = await _async_start_check(hass, flow_id)

    _assert_progress(result, progress_action, dict(shown))
    check = _check_task(hass, flow_id)

    await _async_deliver(hass, before)
    assert not check.done()
    await _async_deliver(hass, after)

    result = await _async_finish_check(hass, flow_id, check)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == shown["name"]
    assert result["data"][CONF_DEVICE_TYPE] == status.device_type_id
    assert result["result"].unique_id == FRIDGE_ADDRESS
    assert result["result"].state is ConfigEntryState.LOADED


@pytest.mark.parametrize(
    ("before", "after"),
    [
        pytest.param(FRIDGE_IDLE, FRIDGE_DOOR_OPEN, id="fridge_door_opened"),
        pytest.param(FRIDGE_DOOR_OPEN, FRIDGE_IDLE, id="fridge_door_closed"),
        pytest.param(FRIDGE_IDLE, FRIDGE_SETPOINT_36F, id="fridge_setpoint_changed"),
        pytest.param(FRIDGE_SETPOINT_36F, FRIDGE_IDLE, id="fridge_setpoint_restored"),
        pytest.param(FRIDGE_IDLE, FRIDGE_CELSIUS, id="fridge_unit_changed"),
        pytest.param(FRIDGE_IDLE, FRIDGE_POWER_COOL, id="fridge_power_cool_started"),
        pytest.param(FRIDGE_POWER_COOL, FRIDGE_IDLE, id="fridge_power_cool_stopped"),
        pytest.param(
            FRIDGE_IDLE, FRIDGE_POWER_FREEZE, id="fridge_power_freeze_started"
        ),
        pytest.param(
            FRIDGE_POWER_FREEZE, FRIDGE_IDLE, id="fridge_power_freeze_stopped"
        ),
        pytest.param(WASHER_RUNNING, WASHER_PAUSED, id="washer_paused"),
        pytest.param(WASHER_PAUSED, WASHER_RUNNING, id="washer_resumed"),
        pytest.param(WASHER_RUNNING, WASHER_FINISHED, id="washer_stopped"),
        pytest.param(WASHER_READY, WASHER_OFF, id="washer_switched_off"),
        pytest.param(WASHER_OFF, WASHER_READY, id="washer_switched_on"),
        pytest.param(
            WASHER_RUNNING, WASHER_LOCAL_CONTROL, id="washer_smart_control_disabled"
        ),
        pytest.param(DRYER_RUNNING, DRYER_PAUSED, id="dryer_paused"),
        pytest.param(COMBO_PAUSED, COMBO_RUNNING, id="combo_resumed"),
        pytest.param(OVEN_STANDBY, OVEN_COOKING, id="oven_started"),
        pytest.param(OVEN_COOKING, OVEN_STANDBY, id="oven_stopped"),
        pytest.param(RANGE_STANDBY, RANGE_COOKING, id="range_started"),
        pytest.param(MICROWAVE_STANDBY, MICROWAVE_COOKING, id="microwave_started"),
        pytest.param(COOKTOP_STANDBY, COOKTOP_COOKING, id="cooktop_started"),
        pytest.param(
            COOKTOP_COOKING, COOKTOP_LOCAL_CONTROL, id="cooktop_smart_control_disabled"
        ),
        pytest.param(AIR_PURIFIER_OFF, AIR_PURIFIER_ON, id="air_purifier_switched_on"),
        pytest.param(AIR_PURIFIER_ON, AIR_PURIFIER_OFF, id="air_purifier_switched_off"),
        pytest.param(
            AIR_CONDITIONER_ON, AIR_CONDITIONER_OFF, id="air_conditioner_switched_off"
        ),
        pytest.param(ROBOT_VACUUM_DOCKED, ROBOT_VACUUM_CLEANING, id="vacuum_started"),
        pytest.param(ROBOT_VACUUM_CLEANING, ROBOT_VACUUM_DOCKED, id="vacuum_stopped"),
        pytest.param(
            ROBOT_VACUUM_CLEANING, ROBOT_VACUUM_RETURNING, id="vacuum_sent_home"
        ),
    ],
)
async def test_check_passes_when_appliance_is_operated(
    hass: HomeAssistant, before: bytes, after: bytes
) -> None:
    """Test the changes that only somebody at the appliance can cause."""
    assert _operated(before) != _operated(before, after)
    result = await _async_start_discovery(hass, before)
    flow_id = result["flow_id"]
    await _async_start_check(hass, flow_id)
    check = _check_task(hass, flow_id)

    # The identity frames the appliance sends in between make no difference.
    await _async_deliver(hass, before, FRIDGE_420C, before)
    assert not check.done()
    assert _step_id(hass, flow_id) == "verify"
    await _async_deliver(hass, FRIDGE_420C, after)

    result = await _async_finish_check(hass, flow_id, check)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == FRIDGE_ADDRESS
    assert result["result"].state is ConfigEntryState.LOADED
    assert _flows(hass) == []


async def test_check_keeps_what_it_learns_about_appliance(hass: HomeAssistant) -> None:
    """Test a serial number tail heard during the check ending up in the entry."""
    result = await _async_start_discovery(hass, FRIDGE_IDLE)
    flow_id = result["flow_id"]
    _assert_menu(result, "bluetooth_confirm", _placeholders("Samsung Refrigerator"))
    await _async_start_check(hass, flow_id)
    check = _check_task(hass, flow_id)

    await _async_deliver(hass, FRIDGE_IDLE, SCAN_RSP)
    assert not check.done()
    result = await _async_show(hass, flow_id)
    _assert_progress(
        result, "verify_refrigerator", _placeholders("Samsung Refrigerator (231A)")
    )
    await _async_deliver(hass, FRIDGE_DOOR_OPEN)

    result = await _async_finish_check(hass, flow_id, check)
    _assert_entry(
        result,
        title="Samsung Refrigerator (231A)",
        device_type=0x00,
        serial_tail="231A",
    )


async def test_check_only_listens_to_its_own_appliance(hass: HomeAssistant) -> None:
    """Test a neighbor's appliance changing state while the user's is checked."""
    result = await _async_start_discovery(hass, FRIDGE_IDLE)
    flow_id = result["flow_id"]
    await _async_start_check(hass, flow_id)
    check = _check_task(hass, flow_id)
    await _async_deliver(hass, FRIDGE_IDLE)

    await _async_deliver(
        hass,
        FRIDGE_IDLE,
        FRIDGE_DOOR_OPEN,
        FRIDGE_420C,
        FRIDGE_POWER_COOL,
        address=NEIGHBOR_ADDRESS,
    )

    assert not check.done()
    assert _step_id(hass, flow_id) == "verify"
    assert hass.config_entries.async_entries(DOMAIN) == []

    # The check is alive all the while: the right appliance still passes it.
    await _async_deliver(hass, FRIDGE_DOOR_OPEN)

    result = await _async_finish_check(hass, flow_id, check)
    entry = _assert_entry(
        result, title="Samsung Refrigerator", device_type=0x00, serial_tail=None
    )
    assert hass.config_entries.async_entries(DOMAIN) == [entry]


async def test_discovered_appliance_is_checked_and_sets_up(hass: HomeAssistant) -> None:
    """Test the whole path from an advertisement to a checked config entry."""
    await _async_inject(hass, FRIDGE_IDLE_WITH_SCAN_RSP)
    await _async_inject(hass, FRIDGE_420C)
    flows = _flows(hass)
    assert len(flows) == 1
    flow_id = flows[0]["flow_id"]
    result = await _async_show(hass, flow_id)
    _assert_menu(
        result, "bluetooth_confirm", _placeholders("Samsung Refrigerator (231A)")
    )

    result = await _async_start_check(hass, flow_id)
    _assert_progress(
        result, "verify_refrigerator", _placeholders("Samsung Refrigerator (231A)")
    )
    check = _check_task(hass, flow_id)
    await _async_deliver(hass, FRIDGE_420C, FRIDGE_IDLE, FRIDGE_420C)
    assert not check.done()
    await _async_deliver(hass, FRIDGE_DOOR_OPEN)

    result = await _async_finish_check(hass, flow_id, check)
    entry = _assert_entry(
        result,
        title="Samsung Refrigerator (231A)",
        device_type=0x00,
        serial_tail="231A",
    )

    # The appliance keeps broadcasting; it is not discovered a second time.
    await _async_inject(hass, FRIDGE_420C)
    await _async_inject(hass, FRIDGE_IDLE_WITH_SCAN_RSP)
    assert _flows(hass) == []
    assert hass.config_entries.async_entries(DOMAIN) == [entry]


@pytest.mark.parametrize(
    ("before", "after", "title"),
    [
        pytest.param(
            FRIDGE_WITHOUT_DOOR,
            FRIDGE_WITHOUT_DOOR_36F,
            "Samsung Refrigerator",
            id="refrigerator",
        ),
        pytest.param(
            WINE_CELLAR_WITHOUT_DOOR,
            WINE_CELLAR_WITHOUT_DOOR_COOLER,
            "Samsung Wine Cellar",
            id="wine_cellar",
        ),
    ],
)
async def test_check_of_refrigerator_that_reports_no_door(
    hass: HomeAssistant, before: bytes, after: bytes, title: str
) -> None:
    """Test a refrigerator whose frames do not say where a door is."""
    appliance = SamsungAppliance()
    assert appliance.update(before) is not None
    assert appliance.product_group is ProductGroup.REFRIGERATOR
    assert not appliance.has_door
    result = await _async_start_discovery(hass, before)
    flow_id = result["flow_id"]
    _assert_menu(result, "bluetooth_confirm", _placeholders(title))

    result = await _async_start_check(hass, flow_id)

    # Opening a door could not be seen, so the user is not asked to.
    _assert_progress(result, VERIFY_REFRIGERATOR_SETTINGS, _placeholders(title))
    check = _check_task(hass, flow_id)
    await _async_deliver(hass, before, FRIDGE_420C)
    assert not check.done()
    await _async_deliver(hass, after)

    result = await _async_finish_check(hass, flow_id, check)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == title


async def test_check_asks_for_door_once_refrigerator_reported_one(
    hass: HomeAssistant, flow_clock: _FlowClock
) -> None:
    """Test a refrigerator whose door record is first heard during the check."""
    # Found ten minutes ago, so the check starts from what it hears first.
    result = await _async_start_discovery(
        hass, FRIDGE_WITHOUT_DOOR, monotonic_time=flow_clock.ago(600)
    )
    flow_id = result["flow_id"]
    shown = _placeholders("Samsung Refrigerator", age="600")
    result = await _async_start_check(hass, flow_id)
    _assert_progress(result, VERIFY_REFRIGERATOR_SETTINGS, shown)
    check = _check_task(hass, flow_id)

    await _async_deliver(hass, FRIDGE_IDLE)

    assert not check.done()
    result = await _async_show(hass, flow_id)
    _assert_progress(result, "verify_refrigerator", shown)
    await _async_deliver(hass, FRIDGE_420C, FRIDGE_DOOR_OPEN)
    result = await _async_finish_check(hass, flow_id, check)
    assert result["type"] is FlowResultType.CREATE_ENTRY


@pytest.mark.parametrize(
    "heard_since",
    [
        pytest.param([], id="status_frame_heard_last"),
        # What a scanner that drops repeated advertisements reports between
        # two bursts of status frames, for up to a quarter of a minute.
        pytest.param([FRIDGE_420C], id="identity_frame_heard_last"),
        pytest.param(
            [FRIDGE_420C, SCAN_RSP, FRIDGE_420C_WITH_SCAN_RSP],
            id="identity_frames_and_scan_responses_heard_last",
        ),
    ],
)
@pytest.mark.parametrize("age", [0.3, 5, BASELINE_MAX_AGE - 0.001, BASELINE_MAX_AGE])
@pytest.mark.parametrize(("before", "after", "progress_action"), QUICK_OWNERS)
async def test_check_compares_with_recent_frame_from_before_it_began(
    hass: HomeAssistant,
    flow_clock: _FlowClock,
    before: bytes,
    after: bytes,
    progress_action: str,
    age: float,
    heard_since: list[bytes],
) -> None:
    """Test an owner who operates the appliance before it is heard again."""
    # The last status frame before the check shows the appliance as the user
    # found it, a moment ago.
    await _async_inject(hass, before, monotonic_time=flow_clock.ago(age))
    for payload in heard_since:
        await _async_inject(hass, payload, monotonic_time=flow_clock.ago(age / 2))
    flow_id = _flows(hass)[0]["flow_id"]
    result = await _async_start_check(hass, flow_id)
    assert result["progress_action"] == progress_action
    check = _check_task(hass, flow_id)
    assert not check.done()

    # The first status frame of the check already shows what the user was
    # asked for, and nothing changes after it: the door is left open.
    await _async_deliver(hass, after)

    assert check.done()
    result = await _async_finish_check(hass, flow_id, check)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == FRIDGE_ADDRESS


@pytest.mark.parametrize(
    ("age", "compared"),
    [
        pytest.param(0.3, True, id="a_moment_ago"),
        pytest.param(BASELINE_MAX_AGE, True, id="just_recent_enough"),
        pytest.param(BASELINE_MAX_AGE + 0.001, False, id="just_too_long_ago"),
        pytest.param(600, False, id="ten_minutes_ago"),
    ],
)
@pytest.mark.parametrize("heard", ["at_discovery", "while_menu_was_shown", "by_picker"])
async def test_check_compares_with_state_flow_heard_last(
    hass: HomeAssistant,
    flow_clock: _FlowClock,
    heard: str,
    age: float,
    compared: bool,
) -> None:
    """Test every way a flow comes to know the state it starts a check from."""
    # The door was closed when the refrigerator was last heard with a status
    # frame. Home Assistant remembers a later identity frame, or nothing.
    closed_at = flow_clock.ago(age)
    if heard == "at_discovery":
        result = await _async_start_discovery(
            hass, FRIDGE_IDLE, monotonic_time=closed_at
        )
    elif heard == "while_menu_was_shown":
        result = await _async_start_discovery(
            hass, FRIDGE_DOOR_OPEN, monotonic_time=flow_clock.ago(age + 3600)
        )
        await _async_inject(hass, FRIDGE_IDLE, monotonic_time=closed_at)
        await _async_inject(hass, FRIDGE_420C, monotonic_time=flow_clock.ago(age / 2))
    else:
        _mock_entry(FRIDGE_ADDRESS, source=SOURCE_IGNORE).add_to_hass(hass)
        await _async_inject(hass, FRIDGE_IDLE, monotonic_time=closed_at)
        with _spy_on_scan() as scan, _flow_delay("USER_SCAN_WINDOW", USER_SCAN_WINDOW):
            picker = hass.async_create_task(_async_start_user_flow(hass))
            await _async_wait_for(scan.listening)
            await _async_deliver(
                hass, FRIDGE_420C, monotonic_time=flow_clock.ago(age / 2)
            )
            _async_elapse(hass, USER_SCAN_WINDOW)
            result = await picker
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], user_input={CONF_ADDRESS: FRIDGE_ADDRESS}
        )
    flow_id = result["flow_id"]
    assert result["type"] is FlowResultType.MENU
    await _async_start_check(hass, flow_id)
    check = _check_task(hass, flow_id)

    # The first status frame of the check shows the door open. That is a
    # change if the closed door is recent enough to compare with. If it is
    # not, the open door is where the check starts from.
    await _async_deliver(hass, FRIDGE_DOOR_OPEN, monotonic_time=flow_clock.now)
    assert check.done() is compared
    await _async_deliver(hass, FRIDGE_420C, FRIDGE_IDLE, monotonic_time=flow_clock.now)

    result = await _async_finish_check(hass, flow_id, check)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == FRIDGE_ADDRESS


# --- The ownership check: not passing ------------------------------------------


@pytest.mark.parametrize(
    "seconds_ago", [0, 600], ids=["found_just_now", "found_long_ago"]
)
@pytest.mark.parametrize(
    ("discovered", "heard", "title"),
    [
        pytest.param(FRIDGE_IDLE, [], "Samsung Refrigerator", id="silence"),
        pytest.param(
            FRIDGE_IDLE,
            [FRIDGE_420C, SCAN_RSP, FRIDGE_420C_WITH_SCAN_RSP, OTHER_420C, SCAN_RSP],
            "Samsung Refrigerator (231A)",
            id="identity_frames_and_scan_responses",
        ),
        pytest.param(
            FRIDGE_IDLE,
            [
                FRIDGE_IDLE,
                FRIDGE_420C,
                FRIDGE_IDLE,
                SCAN_RSP,
                FRIDGE_IDLE_WITH_SCAN_RSP,
                FRIDGE_420C_WITH_SCAN_RSP,
                FRIDGE_IDLE,
            ],
            "Samsung Refrigerator (231A)",
            id="same_status_frame_again_and_again",
        ),
        pytest.param(
            WASHER_RUNNING,
            [
                WASHER_RUNNING,
                WASHER_A_MINUTE_LATER,
                WASHER_ALMOST_DONE,
                WASHER_A_MINUTE_LATER,
            ],
            "Samsung Washer",
            id="washer_remaining_time_and_progress",
        ),
        pytest.param(
            COMBO_RUNNING,
            [COMBO_RUNNING, COMBO_A_MINUTE_LATER, COMBO_RUNNING],
            "Samsung Washer Dryer Combo",
            id="combo_remaining_time_and_progress",
        ),
        pytest.param(
            FRIDGE_IDLE,
            [
                FRIDGE_IDLE,
                bytes.fromhex("421f"),
                bytes.fromhex("421f00"),
                bytes.fromhex("1f42000004010301"),
                # Cut short inside its records: the open door is not read.
                FRIDGE_DOOR_OPEN_TRUNCATED,
                SAMSUNG_TV_4204,
                GALAXY_BUDS_4209,
                b"",
            ],
            "Samsung Refrigerator",
            id="frames_that_are_not_understood",
        ),
        pytest.param(
            MINIMAL_STATUS,
            [MINIMAL_STATUS, FRIDGE_420C, MINIMAL_STATUS],
            "Samsung Washer",
            id="status_frames_without_fields",
        ),
    ],
)
async def test_check_does_not_pass(
    hass: HomeAssistant,
    flow_clock: _FlowClock,
    discovered: bytes,
    heard: list[bytes],
    title: str,
    seconds_ago: int,
) -> None:
    """Test broadcasts that do not prove somebody is at the appliance."""
    # Whether the check starts from the state the flow knows or from the
    # first status frame it hears: nothing in these broadcasts changes.
    result = await _async_start_discovery(
        hass, discovered, monotonic_time=flow_clock.ago(seconds_ago)
    )
    flow_id = result["flow_id"]
    await _async_start_check(hass, flow_id)
    check = _check_task(hass, flow_id)

    await _async_deliver(hass, *heard)

    result = await _async_time_out(hass, flow_id, check)
    age = "0" if heard else str(seconds_ago)
    _assert_menu(result, "verify_failed", _placeholders(title, age=age))
    assert hass.config_entries.async_entries(DOMAIN) == []


@pytest.mark.parametrize(
    ("discovered", "heard", "title"),
    [
        pytest.param(
            FRIDGE_IDLE,
            [
                FRIDGE_DOOR_OPEN,
                FRIDGE_420C,
                FRIDGE_DOOR_OPEN,
                FRIDGE_DOOR_OPEN_WITH_SCAN_RSP,
            ],
            "Samsung Refrigerator (231A)",
            id="door_opened",
        ),
        pytest.param(
            FRIDGE_DOOR_OPEN,
            [FRIDGE_IDLE, FRIDGE_420C, FRIDGE_IDLE],
            "Samsung Refrigerator",
            id="door_closed",
        ),
        pytest.param(
            FRIDGE_IDLE,
            [FRIDGE_SETPOINT_36F, FRIDGE_420C, FRIDGE_SETPOINT_36F],
            "Samsung Refrigerator",
            id="setpoint_changed",
        ),
        pytest.param(
            FRIDGE_IDLE,
            [FRIDGE_POWER_COOL, FRIDGE_420C, FRIDGE_POWER_COOL],
            "Samsung Refrigerator",
            id="power_cool_started",
        ),
        pytest.param(
            WASHER_READY,
            [WASHER_RUNNING, WASHER_A_MINUTE_LATER, FRIDGE_420C, WASHER_ALMOST_DONE],
            "Samsung Washer",
            id="washer_started_and_keeps_running",
        ),
        pytest.param(
            OVEN_STANDBY,
            [OVEN_COOKING, FRIDGE_420C, OVEN_COOKING],
            "Samsung Oven",
            id="oven_started",
        ),
        pytest.param(
            AIR_PURIFIER_OFF,
            [AIR_PURIFIER_ON, FRIDGE_420C, AIR_PURIFIER_ON],
            "Samsung Air Purifier",
            id="air_purifier_switched_on",
        ),
        pytest.param(
            ROBOT_VACUUM_DOCKED,
            [ROBOT_VACUUM_CLEANING, FRIDGE_420C, ROBOT_VACUUM_CLEANING],
            "Samsung Robot Vacuum",
            id="vacuum_started",
        ),
    ],
)
async def test_check_does_not_pass_for_change_since_appliance_was_last_heard(
    hass: HomeAssistant,
    flow_clock: _FlowClock,
    discovered: bytes,
    heard: list[bytes],
    title: str,
) -> None:
    """Test an appliance that was operated at some time before the check."""
    # It was found ten minutes ago and not heard since. Whoever operated it in
    # the meantime did not do so because the user was asked to, and nothing
    # changes during the check.
    result = await _async_start_discovery(
        hass, discovered, monotonic_time=flow_clock.ago(600)
    )
    flow_id = result["flow_id"]
    await _async_start_check(hass, flow_id)
    check = _check_task(hass, flow_id)

    await _async_deliver(hass, *heard)

    result = await _async_time_out(hass, flow_id, check)
    _assert_menu(result, "verify_failed", _placeholders(title))
    assert hass.config_entries.async_entries(DOMAIN) == []


async def test_check_does_not_count_type_without_check(hass: HomeAssistant) -> None:
    """Test the address turning into an appliance that cannot be checked."""
    result = await _async_start_discovery(hass, FRIDGE_IDLE)
    flow_id = result["flow_id"]
    await _async_start_check(hass, flow_id)
    check = _check_task(hass, flow_id)

    await _async_deliver(hass, FRIDGE_IDLE, HOOD_STATUS)

    assert not check.done()
    # The flow goes on showing an instruction, although the type has none.
    result = await _async_show(hass, flow_id)
    _assert_progress(result, "verify_refrigerator", _placeholders("Samsung Hood"))
    result = await _async_time_out(hass, flow_id, check)
    _assert_menu(result, "verify_failed", _placeholders("Samsung Hood"))


async def test_check_does_not_compare_with_frame_from_before_it_began(
    hass: HomeAssistant,
) -> None:
    """Test a status frame that is the first one heard since the check began."""
    # The appliance is at the edge of range: it was last heard ten minutes ago,
    # with its door closed. Whoever opened the door since then did not do so
    # because the user was asked to.
    await _async_inject(hass, FRIDGE_IDLE, monotonic_time=time.monotonic() - 600)
    flows = _flows(hass)
    assert len(flows) == 1
    flow_id = flows[0]["flow_id"]
    await _async_start_check(hass, flow_id)
    check = _check_task(hass, flow_id)

    await _async_deliver(hass, FRIDGE_DOOR_OPEN)

    assert not check.done()
    result = await _async_time_out(hass, flow_id, check)
    _assert_menu(result, "verify_failed", _placeholders("Samsung Refrigerator"))


@pytest.mark.parametrize("age", [BASELINE_MAX_AGE + 0.001, 60, 600, 86400])
@pytest.mark.parametrize(("before", "after", "progress_action"), QUICK_OWNERS)
async def test_check_does_not_compare_with_older_frame_from_before_it_began(
    hass: HomeAssistant,
    flow_clock: _FlowClock,
    before: bytes,
    after: bytes,
    progress_action: str,
    age: float,
) -> None:
    """Test a change since the appliance was last heard, some time ago."""
    await _async_inject(hass, before, monotonic_time=flow_clock.ago(age))
    flow_id = _flows(hass)[0]["flow_id"]
    result = await _async_start_check(hass, flow_id)
    assert result["progress_action"] == progress_action
    check = _check_task(hass, flow_id)

    # Whoever did this need not have done so because the user was asked to.
    await _async_deliver(hass, after, FRIDGE_420C, after)
    assert not check.done()
    assert _step_id(hass, flow_id) == "verify"

    # What the check heard first is what it compares with: undoing it passes.
    await _async_deliver(hass, before)
    assert check.done()
    result = await _async_finish_check(hass, flow_id, check)
    assert result["type"] is FlowResultType.CREATE_ENTRY


@pytest.mark.parametrize(
    "last_advertisement",
    [
        pytest.param(FRIDGE_420C, id="identity"),
        pytest.param(SCAN_RSP, id="scan_response"),
        pytest.param(FRIDGE_DOOR_OPEN_TRUNCATED, id="truncated_status"),
    ],
)
async def test_check_does_not_compare_with_old_state_after_recent_other_frame(
    hass: HomeAssistant, flow_clock: _FlowClock, last_advertisement: bytes
) -> None:
    """Test the last advertisement before the check not telling the state."""
    # The appliance alternates its frames, so what Home Assistant remembers of
    # it is often not a status frame. That it is recent does not make the
    # state that was heard longer ago a recent one.
    await _async_inject(
        hass, FRIDGE_IDLE, monotonic_time=flow_clock.ago(BASELINE_MAX_AGE + 5)
    )
    await _async_inject(hass, last_advertisement, monotonic_time=flow_clock.ago(1))
    flow_id = _flows(hass)[0]["flow_id"]
    await _async_start_check(hass, flow_id)
    check = _check_task(hass, flow_id)

    await _async_deliver(hass, FRIDGE_DOOR_OPEN, FRIDGE_420C, FRIDGE_DOOR_OPEN)
    assert not check.done()
    assert _step_id(hass, flow_id) == "verify"

    await _async_deliver(hass, FRIDGE_IDLE)
    assert check.done()
    result = await _async_finish_check(hass, flow_id, check)
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_check_does_not_compare_with_discovery_after_truncated_frame(
    hass: HomeAssistant, flow_clock: _FlowClock
) -> None:
    """Test a truncated frame not bringing the state of the discovery back."""
    # The door was closed when the refrigerator was discovered, ten minutes
    # ago, and opened before the check began. Nothing changes during the check.
    result = await _async_start_discovery(
        hass, FRIDGE_IDLE, monotonic_time=flow_clock.ago(600)
    )
    flow_id = result["flow_id"]
    await _async_start_check(hass, flow_id)
    check = _check_task(hass, flow_id)

    await _async_deliver(
        hass,
        FRIDGE_DOOR_OPEN_TRUNCATED,
        FRIDGE_DOOR_OPEN,
        FRIDGE_420C,
        FRIDGE_DOOR_OPEN,
    )

    assert not check.done()
    result = await _async_time_out(hass, flow_id, check)
    _assert_menu(result, "verify_failed", _placeholders("Samsung Refrigerator"))


# --- The ownership check: running out of time ----------------------------------


async def test_check_times_out(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture, listeners: list[MagicMock]
) -> None:
    """Test nothing changing until the check gives up."""
    progressed = async_capture_events(hass, EVENT_DATA_ENTRY_FLOW_PROGRESSED)
    result = await _async_start_discovery(hass, FRIDGE_IDLE)
    flow_id = result["flow_id"]
    await _async_start_check(hass, flow_id)
    check = _check_task(hass, flow_id)
    await _async_deliver(hass, FRIDGE_IDLE)

    # Not yet: the user needs the time to walk to the appliance.
    _async_elapse(hass, VERIFY_TIMEOUT - 10)
    await _async_yield()
    assert not check.done()
    assert _step_id(hass, flow_id) == "verify"
    listeners[0].assert_not_called()
    assert progressed == []

    _async_elapse(hass, VERIFY_TIMEOUT)
    assert await _async_outcome(check) is False
    await _async_settle(hass)

    # The check has left nothing behind. The flow goes on listening: the
    # user can try again.
    assert _flow(hass, flow_id)._waiters == []
    listeners[0].assert_not_called()
    assert [event.data for event in progressed] == [
        {"handler": DOMAIN, "flow_id": flow_id, "refresh": True}
    ]
    step = hass.config_entries.flow._progress[flow_id].cur_step
    assert step is not None
    assert step["type"] is FlowResultType.SHOW_PROGRESS_DONE
    assert step["step_id"] == "verify_failed"

    result = await _async_show(hass, flow_id)

    _assert_menu(result, "verify_failed", _placeholders("Samsung Refrigerator"))
    assert result["flow_id"] == flow_id
    flows = _flows(hass)
    assert len(flows) == 1
    assert flows[0]["step_id"] == "verify_failed"
    assert hass.config_entries.async_entries(DOMAIN) == []
    assert len(listeners) == 1
    assert _errors(caplog) == []

    # The appliance being operated now is too late to count.
    await _async_inject(hass, FRIDGE_DOOR_OPEN)
    assert _step_id(hass, flow_id) == "verify_failed"
    assert hass.config_entries.async_entries(DOMAIN) == []


async def test_failed_check_can_be_repeated(
    hass: HomeAssistant, listeners: list[MagicMock]
) -> None:
    """Test trying again: a new check, on the listener the flow has had all along."""
    result = await _async_start_discovery(hass, FRIDGE_IDLE)
    flow_id = result["flow_id"]
    await _async_start_check(hass, flow_id)
    check = _check_task(hass, flow_id)
    await _async_deliver(hass, FRIDGE_IDLE, FRIDGE_420C)
    result = await _async_time_out(hass, flow_id, check)
    _assert_menu(result, "verify_failed", _placeholders("Samsung Refrigerator"))

    result = await _async_start_check(hass, flow_id)

    _assert_progress(
        result, "verify_refrigerator", _placeholders("Samsung Refrigerator")
    )
    second_check = _check_task(hass, flow_id)
    assert second_check is not check
    assert len(listeners) == 1
    listeners[0].assert_not_called()

    # The closed door that was heard a moment ago is what this check starts
    # from as well.
    await _async_deliver(hass, FRIDGE_420C, FRIDGE_IDLE)
    assert not second_check.done()
    await _async_deliver(hass, FRIDGE_420C, FRIDGE_DOOR_OPEN)

    result = await _async_finish_check(hass, flow_id, second_check)
    entry = _assert_entry(
        result, title="Samsung Refrigerator", device_type=0x00, serial_tail=None
    )
    assert hass.config_entries.async_entries(DOMAIN) == [entry]
    listeners[0].assert_called_once_with()
    assert _flows(hass) == []


async def test_repeated_check_does_not_compare_with_what_earlier_check_heard(
    hass: HomeAssistant, flow_clock: _FlowClock
) -> None:
    """Test trying again after the appliance was out of reach for a while."""
    result = await _async_start_discovery(
        hass, FRIDGE_IDLE, monotonic_time=flow_clock.now
    )
    flow_id = result["flow_id"]
    await _async_start_check(hass, flow_id)
    check = _check_task(hass, flow_id)
    await _async_deliver(hass, FRIDGE_IDLE, FRIDGE_420C, monotonic_time=flow_clock.now)
    await _async_time_out(hass, flow_id, check)

    flow_clock.now += VERIFY_TIMEOUT
    await _async_start_check(hass, flow_id)
    second_check = _check_task(hass, flow_id)

    # The door was opened between the two checks: that proves nothing, and
    # the closed door the first check saw is not what this one compares with.
    await _async_deliver(hass, FRIDGE_DOOR_OPEN, monotonic_time=flow_clock.now)
    assert not second_check.done()
    await _async_deliver(hass, FRIDGE_420C, FRIDGE_IDLE, monotonic_time=flow_clock.now)

    result = await _async_finish_check(hass, flow_id, second_check)
    _assert_entry(
        result, title="Samsung Refrigerator", device_type=0x00, serial_tail=None
    )


async def test_failed_check_can_fail_again(hass: HomeAssistant) -> None:
    """Test a second check that runs out of time as well."""
    result = await _async_start_discovery(hass, WASHER_RUNNING)
    flow_id = result["flow_id"]
    await _async_start_check(hass, flow_id)
    await _async_deliver(hass, WASHER_RUNNING)
    await _async_time_out(hass, flow_id, _check_task(hass, flow_id))

    result = await _async_start_check(hass, flow_id)
    _assert_progress(result, "verify_laundry", _placeholders("Samsung Washer"))
    await _async_deliver(hass, WASHER_A_MINUTE_LATER)
    result = await _async_time_out(hass, flow_id, _check_task(hass, flow_id))

    _assert_menu(result, "verify_failed", _placeholders("Samsung Washer"))
    assert hass.config_entries.async_entries(DOMAIN) == []
    assert len(_flows(hass)) == 1


async def test_failed_check_can_be_overruled(hass: HomeAssistant) -> None:
    """Test adding the appliance although it was not seen being operated."""
    result = await _async_start_discovery(hass, FRIDGE_IDLE_WITH_SCAN_RSP)
    flow_id = result["flow_id"]
    await _async_start_check(hass, flow_id)
    result = await _async_time_out(hass, flow_id, _check_task(hass, flow_id))
    _assert_menu(result, "verify_failed", _placeholders("Samsung Refrigerator (231A)"))

    result = await _async_add(hass, flow_id)

    entry = _assert_entry(
        result,
        title="Samsung Refrigerator (231A)",
        device_type=0x00,
        serial_tail="231A",
    )
    assert hass.config_entries.async_entries(DOMAIN) == [entry]
    assert _flows(hass) == []


@pytest.mark.parametrize("option", ["verified", "bluetooth_confirm", "verify_failed"])
async def test_failed_check_cannot_be_declared_passed(
    hass: HomeAssistant, option: str
) -> None:
    """Test the menu after a failed check not leading anywhere else."""
    result = await _async_start_discovery(hass, FRIDGE_IDLE)
    flow_id = result["flow_id"]
    await _async_start_check(hass, flow_id)
    await _async_time_out(hass, flow_id, _check_task(hass, flow_id))

    with pytest.raises(InvalidData):
        await _async_choose(hass, flow_id, option)

    assert _step_id(hass, flow_id) == "verify_failed"
    assert hass.config_entries.async_entries(DOMAIN) == []


# --- The ownership check: being interrupted ------------------------------------


async def test_closing_flow_stops_check(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture, listeners: list[MagicMock]
) -> None:
    """Test the flow being closed while it waits for the appliance."""
    result = await _async_start_discovery(hass, FRIDGE_IDLE)
    flow_id = result["flow_id"]
    await _async_start_check(hass, flow_id)
    check = _check_task(hass, flow_id)
    await _async_deliver(hass, FRIDGE_IDLE)
    assert len(listeners) == 1
    listeners[0].assert_not_called()

    hass.config_entries.flow.async_abort(flow_id)
    await _async_settle(hass)

    assert check.cancelled()
    listeners[0].assert_called_once_with()
    assert len(listeners) == 1
    assert _flows(hass) == []
    assert hass.config_entries.async_entries(DOMAIN) == []
    with pytest.raises(UnknownFlow):
        await _async_show(hass, flow_id)
    assert _errors(caplog) == []


async def test_adding_appliance_elsewhere_stops_check(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture, listeners: list[MagicMock]
) -> None:
    """Test the appliance being added by hand while its discovery is checking."""
    await _async_inject(hass, FRIDGE_IDLE_WITH_SCAN_RSP)
    discovery_id = _flows(hass)[0]["flow_id"]
    await _async_start_check(hass, discovery_id)
    check = _check_task(hass, discovery_id)
    assert len(listeners) == 1

    result = await _async_start_user_flow(hass)
    # The picker listened while it scanned and no longer does.
    assert len(listeners) == 2
    listeners[1].assert_called_once_with()
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input={CONF_ADDRESS: FRIDGE_ADDRESS}
    )
    assert result["type"] is FlowResultType.MENU
    assert not check.done()
    # Each of the two flows follows the appliance on its own.
    assert len(listeners) == 3
    listeners[0].assert_not_called()
    listeners[2].assert_not_called()
    result = await _async_add(hass, result["flow_id"])

    entry = _assert_entry(
        result,
        title="Samsung Refrigerator (231A)",
        device_type=0x00,
        serial_tail="231A",
        source=SOURCE_USER,
    )
    assert check.cancelled()
    listeners[0].assert_called_once_with()
    listeners[2].assert_called_once_with()
    assert _flows(hass) == []
    assert hass.config_entries.async_entries(DOMAIN) == [entry]
    assert _errors(caplog) == []


async def test_cancelled_check_counts_as_failed(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture, listeners: list[MagicMock]
) -> None:
    """Test a check that is cancelled without the flow being closed."""
    result = await _async_start_discovery(hass, FRIDGE_IDLE)
    flow_id = result["flow_id"]
    await _async_start_check(hass, flow_id)
    check = _check_task(hass, flow_id)

    check.cancel()
    await _async_settle(hass)

    assert check.cancelled()
    assert _flow(hass, flow_id)._waiters == []
    assert _step_id(hass, flow_id) == "verify_failed"
    result = await _async_show(hass, flow_id)
    _assert_menu(result, "verify_failed", _placeholders("Samsung Refrigerator"))
    assert hass.config_entries.async_entries(DOMAIN) == []
    # The flow itself is not over: it goes on listening.
    assert len(listeners) == 1
    listeners[0].assert_not_called()
    assert _errors(caplog) == []


async def test_check_that_fails_counts_as_failed(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Test a check that ends with an error instead of an answer."""
    result = await _async_start_discovery(hass, FRIDGE_IDLE)
    flow_id = result["flow_id"]

    with patch(
        "custom_components.samsung_ble.config_flow.operated_state",
        side_effect=RuntimeError("not understood"),
    ) as compared:
        result = await _async_choose(hass, flow_id, "verify")
        _assert_progress(
            result, "verify_refrigerator", _placeholders("Samsung Refrigerator")
        )
        await _async_settle(hass)

    compared.assert_called_once()
    assert _step_id(hass, flow_id) == "verify_failed"
    result = await _async_show(hass, flow_id)
    _assert_menu(result, "verify_failed", _placeholders("Samsung Refrigerator"))
    assert hass.config_entries.async_entries(DOMAIN) == []
    assert _errors(caplog) == []

    # The user is not stuck: the appliance can still be added.
    result = await _async_add(hass, flow_id)
    _assert_entry(
        result, title="Samsung Refrigerator", device_type=0x00, serial_tail=None
    )


async def test_stopping_home_assistant_stops_check_quietly(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Test Home Assistant being stopped while a check waits for the appliance."""
    result = await _async_start_discovery(hass, FRIDGE_IDLE)
    flow_id = result["flow_id"]
    await _async_start_check(hass, flow_id)
    check = _check_task(hass, flow_id)
    flow = _flow(hass, flow_id)
    await _async_deliver(hass, FRIDGE_IDLE)

    with caplog.at_level(logging.WARNING, logger="homeassistant.core"):
        await hass.async_stop()

    assert check.cancelled()
    assert flow._waiters == []
    # Home Assistant names every task it had to cancel because nobody else did.
    assert [
        record.getMessage()
        for record in caplog.records
        if "still running" in record.getMessage()
    ] == []
    assert _errors(caplog) == []


@pytest.mark.parametrize(
    ("payload", "user_input"),
    [
        pytest.param(FRIDGE_IDLE, {"next_step_id": "add"}, id="added_from_menu"),
        pytest.param(HOOD_STATUS, {}, id="confirmed"),
    ],
)
async def test_appliance_added_elsewhere_is_not_added_again(
    hass: HomeAssistant, payload: bytes, user_input: dict[str, str]
) -> None:
    """Test finishing a flow whose appliance got a config entry in the meantime."""
    result = await _async_start_discovery(hass, payload)
    entry = _mock_entry(FRIDGE_ADDRESS)
    entry.add_to_hass(hass)

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input=user_input
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    # The entry that exists is neither replaced nor changed.
    assert hass.config_entries.async_entries(DOMAIN) == [entry]
    assert entry.title == "Samsung Oven"
    assert entry.data == {CONF_DEVICE_TYPE: 0x51, CONF_SERIAL_TAIL: None}
    assert _flows(hass) == []


async def test_passed_check_does_not_add_appliance_again(hass: HomeAssistant) -> None:
    """Test a check passing for an appliance that was added in the meantime."""
    result = await _async_start_discovery(hass, FRIDGE_IDLE)
    flow_id = result["flow_id"]
    await _async_start_check(hass, flow_id)
    check = _check_task(hass, flow_id)
    entry = _mock_entry(FRIDGE_ADDRESS)
    entry.add_to_hass(hass)

    await _async_deliver(hass, FRIDGE_IDLE, FRIDGE_DOOR_OPEN)
    result = await _async_finish_check(hass, flow_id, check)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert hass.config_entries.async_entries(DOMAIN) == [entry]
    assert entry.title == "Samsung Oven"
    assert _flows(hass) == []


# --- The listener of a flow ----------------------------------------------------


@pytest.mark.parametrize(
    ("payload", "end"),
    [
        pytest.param(FRIDGE_IDLE, _async_add, id="added_from_menu"),
        pytest.param(HOOD_STATUS, _async_confirm, id="confirmed"),
        pytest.param(FRIDGE_IDLE, _async_close, id="menu_closed"),
        pytest.param(FRIDGE_420C, _async_close, id="confirmation_closed"),
    ],
)
async def test_flow_follows_appliance_until_it_ends(
    hass: HomeAssistant,
    listeners: list[MagicMock],
    payload: bytes,
    end: Callable[[HomeAssistant, str], Any],
) -> None:
    """Test the one listener of a flow, from finding the appliance to the end."""
    result = await _async_start_discovery(hass, payload)
    flow_id = result["flow_id"]
    candidate = _flow(hass, flow_id)._candidate
    assert candidate is not None
    assert len(listeners) == 1

    # No step of the flow is running. It hears the appliance all the same.
    await _async_inject(hass, SCAN_RSP, rssi=-71)
    assert candidate.rssi == -71
    result = await _async_show(hass, flow_id)
    shown = result["description_placeholders"]
    assert shown is not None
    assert shown["name"].endswith(" (231A)")
    # Showing a step, with or without a wait, is done on that listener.
    assert len(listeners) == 1
    listeners[0].assert_not_called()

    await end(hass, flow_id)

    listeners[0].assert_called_once_with()
    assert _flows(hass) == []
    # Nothing reaches a flow that is gone.
    await _async_inject(hass, FRIDGE_420C, rssi=-40)
    assert candidate.rssi == -71


async def test_user_flow_follows_appliance_once_it_is_chosen(
    hass: HomeAssistant, listeners: list[MagicMock]
) -> None:
    """Test the listener of a flow that was started by hand."""
    # Ignored, so that the appliance has no discovery flow listening as well.
    _mock_entry(FRIDGE_ADDRESS, source=SOURCE_IGNORE).add_to_hass(hass)
    await _async_inject(hass, FRIDGE_IDLE)
    result = await _async_start_user_flow(hass)
    flow_id = result["flow_id"]
    assert _choices(result) == {FRIDGE_ADDRESS: _label("Samsung Refrigerator")}
    # The picker listened to everything in range while it scanned. It does
    # not follow appliances that may never be chosen.
    assert len(listeners) == 1
    listeners[0].assert_called_once_with()
    await _async_inject(hass, SCAN_RSP, rssi=-71)
    assert len(listeners) == 1

    result = await hass.config_entries.flow.async_configure(
        flow_id, user_input={CONF_ADDRESS: FRIDGE_ADDRESS}
    )

    # It begins with what Home Assistant remembers of the chosen appliance.
    _assert_menu(
        result,
        "bluetooth_confirm",
        _placeholders("Samsung Refrigerator (231A)", rssi="-71"),
    )
    assert _flows(hass)[0]["context"]["title_placeholders"] == {
        "name": "Samsung Refrigerator (231A)"
    }
    assert len(listeners) == 2
    listeners[1].assert_not_called()
    candidate = _flow(hass, flow_id)._candidate
    assert candidate is not None
    progressed = async_capture_events(hass, EVENT_DATA_ENTRY_FLOW_PROGRESSED)
    await _async_inject(hass, FRIDGE_420C, rssi=-48)
    assert candidate.rssi == -48
    # Showing the menu again tells nobody that anything is new: nothing is.
    await _async_show(hass, flow_id)
    assert progressed == []

    result = await _async_add(hass, flow_id)

    _assert_entry(
        result,
        title="Samsung Refrigerator (231A)",
        device_type=0x00,
        serial_tail="231A",
        source=SOURCE_USER,
    )
    listeners[1].assert_called_once_with()
    await _async_inject(hass, FRIDGE_420C, rssi=-40)
    assert candidate.rssi == -48


async def test_discovery_stops_listening_when_its_first_step_is_cancelled(
    hass: HomeAssistant, listeners: list[MagicMock]
) -> None:
    """Test Home Assistant stopping while a discovery waits for a status frame."""
    with (
        _flow_delay("ADVERTISEMENT_WAIT_TIMEOUT", ADVERTISEMENT_WAIT_TIMEOUT),
        _spy_on_listening() as spy,
    ):
        discovery = hass.async_create_task(_async_start_discovery(hass, FRIDGE_420C))
        await _async_wait_for(spy.listening)
        assert len(listeners) == 1
        listeners[0].assert_not_called()

        # What Home Assistant does to the flows that are starting when it stops.
        hass.config_entries.flow.async_shutdown()
        with pytest.raises(asyncio.CancelledError):
            await discovery

    # Not every release tells a flow that never showed a step that it is gone.
    listeners[0].assert_called_once_with()
    assert len(listeners) == 1


async def test_user_flow_follows_appliance_once_when_it_is_chosen_again(
    hass: HomeAssistant, listeners: list[MagicMock]
) -> None:
    """Test the picker being answered again after its first answer was dropped."""
    _mock_entry(FRIDGE_ADDRESS, source=SOURCE_IGNORE).add_to_hass(hass)
    await _async_inject(hass, FRIDGE_420C_WITH_SCAN_RSP)
    result = await _async_start_user_flow(hass)
    flow_id = result["flow_id"]

    with (
        _flow_delay("ADVERTISEMENT_WAIT_TIMEOUT", ADVERTISEMENT_WAIT_TIMEOUT),
        _spy_on_listening() as spy,
    ):
        chosen = hass.async_create_task(
            hass.config_entries.flow.async_configure(
                flow_id, user_input={CONF_ADDRESS: FRIDGE_ADDRESS}
            )
        )
        await _async_wait_for(spy.listening)
        assert len(listeners) == 2
        # The request ends while the flow waits for a status frame. The flow
        # is still there, showing its picker.
        chosen.cancel()
        with pytest.raises(asyncio.CancelledError):
            await chosen
        assert _step_id(hass, flow_id) == "user"
        assert _flow(hass, flow_id)._waiters == []

        spy.listening.clear()
        chosen = hass.async_create_task(
            hass.config_entries.flow.async_configure(
                flow_id, user_input={CONF_ADDRESS: FRIDGE_ADDRESS}
            )
        )
        await _async_wait_for(spy.listening)
        # The flow follows the appliance anew and not twice.
        assert len(listeners) == 3
        listeners[1].assert_called_once_with()
        listeners[2].assert_not_called()
        await _async_deliver(hass, FRIDGE_IDLE)
        result = await chosen

    _assert_menu(
        result, "bluetooth_confirm", _placeholders("Samsung Refrigerator (231A)")
    )
    await _async_add(hass, flow_id)
    listeners[1].assert_called_once_with()
    listeners[2].assert_called_once_with()


async def test_wait_takes_in_advertisements_that_arrive_together(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Test a scanner handing over several advertisements in one go."""
    with (
        _flow_delay("ADVERTISEMENT_WAIT_TIMEOUT", ADVERTISEMENT_WAIT_TIMEOUT),
        _spy_on_listening() as spy,
    ):
        discovery = hass.async_create_task(_async_start_discovery(hass, FRIDGE_420C))
        await _async_wait_for(spy.listening)

        # A proxy reports what it heard in batches. Both of these end the
        # wait, and both are taken in before the flow gets to go on.
        inject_service_info(hass, make_service_info(FRIDGE_IDLE))
        inject_service_info(hass, make_service_info(FRIDGE_DOOR_OPEN_WITH_SCAN_RSP))
        result = await discovery

    assert spy.timeouts == [ADVERTISEMENT_WAIT_TIMEOUT]
    _assert_menu(
        result, "bluetooth_confirm", _placeholders("Samsung Refrigerator (231A)")
    )
    assert _errors(caplog) == []


async def test_check_sees_change_that_is_undone_at_once(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Test two status frames arriving together, the second undoing the first."""
    result = await _async_start_discovery(hass, FRIDGE_IDLE)
    flow_id = result["flow_id"]
    await _async_start_check(hass, flow_id)
    check = _check_task(hass, flow_id)

    # The check looks at every status frame as it arrives, not at whatever
    # the state is by the time it gets to run again.
    inject_service_info(hass, make_service_info(FRIDGE_POWER_COOL))
    inject_service_info(hass, make_service_info(FRIDGE_IDLE))

    result = await _async_finish_check(hass, flow_id, check)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert _errors(caplog) == []


async def test_closing_flow_ends_its_wait(
    hass: HomeAssistant, listeners: list[MagicMock]
) -> None:
    """Test a flow being closed while it waits to learn what it has found."""
    _mock_entry(FRIDGE_ADDRESS, source=SOURCE_IGNORE).add_to_hass(hass)
    await _async_inject(hass, FRIDGE_420C_WITH_SCAN_RSP)
    result = await _async_start_user_flow(hass)
    flow_id = result["flow_id"]

    with (
        _flow_delay("ADVERTISEMENT_WAIT_TIMEOUT", ADVERTISEMENT_WAIT_TIMEOUT),
        _spy_on_listening() as spy,
    ):
        chosen = hass.async_create_task(
            hass.config_entries.flow.async_configure(
                flow_id, user_input={CONF_ADDRESS: FRIDGE_ADDRESS}
            )
        )
        await _async_wait_for(spy.listening)
        flow = _flow(hass, flow_id)
        assert len(flow._waiters) == 1
        listeners[1].assert_not_called()

        hass.config_entries.flow.async_abort(flow_id)

        # The wait is over at once, not when its time is up, and there is
        # nobody left to show a confirmation to.
        with pytest.raises(UnknownFlow):
            async with asyncio.timeout(5):
                await chosen

    assert spy.timeouts == [ADVERTISEMENT_WAIT_TIMEOUT]
    assert flow._waiters == []
    listeners[1].assert_called_once_with()
    assert hass.config_entries.async_entries(DOMAIN, include_ignore=False) == []


# --- Refrigerators of which no frame is understood -----------------------------


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(FRIDGE_DOOR_OPEN_TRUNCATED, id="cut-short"),
        pytest.param(FRIDGE_OTHER_LAYOUT, id="layout-that-is-not-read"),
        *UNRECOGNISED_STATUS_ARRAYS,
        *IMPOSSIBLE_LENGTH_STATUS_ARRAYS,
    ],
)
async def test_refrigerator_known_by_frame_header_only_is_not_checked(
    hass: HomeAssistant, payload: bytes
) -> None:
    """Test a refrigerator whose status frames only tell what it is."""
    status = parse_421f(payload)
    assert status is not None
    assert status.product_group is ProductGroup.REFRIGERATOR
    assert not status.tlv_complete

    result = await _async_start_discovery(hass, payload)
    flow_id = result["flow_id"]

    # Nothing the user did to it would be seen: a check could never pass.
    _assert_confirm_form(result, _placeholders("Samsung Refrigerator"))
    _assert_marked_confirm_only(_flows(hass)[0]["context"])

    # More frames of the kind change nothing, even though they differ. The
    # type is known, so the dialog does not wait when it is opened.
    await _async_inject(hass, FRIDGE_OTHER_LAYOUT)
    await _async_inject(hass, FRIDGE_OTHER_LAYOUT_LATER)
    with (
        _flow_delay("REOPEN_WAIT_TIMEOUT", REOPEN_WAIT_TIMEOUT),
        _spy_on_listening() as spy,
    ):
        result = await _async_show(hass, flow_id)
    assert spy.timeouts == []
    _assert_confirm_form(result, _placeholders("Samsung Refrigerator"))

    result = await _async_confirm(hass, flow_id)

    _assert_entry(
        result, title="Samsung Refrigerator", device_type=0x00, serial_tail=None
    )


async def test_refrigerator_is_checked_once_a_frame_is_understood(
    hass: HomeAssistant,
) -> None:
    """Test a refrigerator whose first frame was cut short and the next is not."""
    result = await _async_start_discovery(hass, FRIDGE_DOOR_OPEN_TRUNCATED)
    flow_id = result["flow_id"]
    _assert_confirm_form(result, _placeholders("Samsung Refrigerator"))
    _assert_marked_confirm_only(_flows(hass)[0]["context"])

    await _async_inject(hass, FRIDGE_IDLE)
    result = await _async_show(hass, flow_id)

    _assert_menu(result, "bluetooth_confirm", _placeholders("Samsung Refrigerator"))
    assert "confirm_only" not in _flows(hass)[0]["context"]
    result = await _async_start_check(hass, flow_id)
    _assert_progress(
        result, "verify_refrigerator", _placeholders("Samsung Refrigerator")
    )
    check = _check_task(hass, flow_id)
    await _async_deliver(hass, FRIDGE_DOOR_OPEN)
    result = await _async_finish_check(hass, flow_id, check)
    _assert_entry(
        result, title="Samsung Refrigerator", device_type=0x00, serial_tail=None
    )


async def test_user_step_does_not_check_refrigerator_known_by_frame_header_only(
    hass: HomeAssistant,
) -> None:
    """Test picking a refrigerator of which no frame is understood."""
    await _async_inject(hass, FRIDGE_OTHER_LAYOUT)
    result = await _async_start_user_flow(hass)
    assert _choices(result) == {FRIDGE_ADDRESS: _label("Samsung Refrigerator")}

    with (
        _flow_delay("ADVERTISEMENT_WAIT_TIMEOUT", ADVERTISEMENT_WAIT_TIMEOUT),
        _spy_on_listening() as spy,
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], user_input={CONF_ADDRESS: FRIDGE_ADDRESS}
        )

    # What it is was heard, so there is nothing to wait for.
    assert spy.timeouts == []
    _assert_confirm_form(result, _placeholders("Samsung Refrigerator"))
    result = await _async_confirm(hass, result["flow_id"])
    _assert_entry(
        result,
        title="Samsung Refrigerator",
        device_type=0x00,
        serial_tail=None,
        source=SOURCE_USER,
    )


async def test_submitted_confirmation_adds_appliance_that_can_be_checked_by_now(
    hass: HomeAssistant,
) -> None:
    """Test a confirmation that is answered after a status frame was heard."""
    result = await _async_start_discovery(hass, FRIDGE_420C)
    flow_id = result["flow_id"]
    _assert_confirm_form(result, _placeholders("Samsung Appliance"))

    # The dialog still shows the plain confirmation. Its answer is not met
    # with a menu the user did not ask for.
    await _async_inject(hass, FRIDGE_IDLE_WITH_SCAN_RSP)
    result = await _async_confirm(hass, flow_id)

    _assert_entry(
        result,
        title="Samsung Refrigerator (231A)",
        device_type=0x00,
        serial_tail="231A",
    )


# --- What the check compares ---------------------------------------------------


def test_operated_state_needs_status_frame() -> None:
    """Test an appliance of which only the identity is known."""
    assert operated_state(SamsungAppliance()) is None
    assert _operated(FRIDGE_420C_WITH_SCAN_RSP) is None
    assert _operated(SCAN_RSP) is None


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(HOOD_STATUS, id="hood"),
        pytest.param(WATER_PURIFIER_STATUS, id="water_purifier"),
        pytest.param(UNKNOWN_TYPE_STATUS, id="unknown_type"),
    ],
)
def test_operated_state_of_type_without_check(payload: bytes) -> None:
    """Test appliance types of which no status field is understood."""
    assert _operated(payload) is None
    assert _operated(FRIDGE_IDLE, payload) is None


@pytest.mark.parametrize(
    ("first", "second"),
    [
        pytest.param(WASHER_RUNNING, WASHER_A_MINUTE_LATER, id="washer_a_minute_later"),
        pytest.param(WASHER_RUNNING, WASHER_ALMOST_DONE, id="washer_almost_done"),
        pytest.param(COMBO_RUNNING, COMBO_A_MINUTE_LATER, id="combo_a_minute_later"),
        pytest.param(FRIDGE_IDLE, FRIDGE_IDLE_WITH_SCAN_RSP, id="fridge_scan_response"),
        pytest.param(
            FRIDGE_DOOR_OPEN, FRIDGE_DOOR_OPEN_TRUNCATED, id="fridge_truncated_frame"
        ),
    ],
)
def test_operated_state_ignores_what_moves_on_its_own(
    first: bytes, second: bytes
) -> None:
    """Test remaining time and progress not looking like somebody's doing."""
    before, after = parse_421f(first), parse_421f(second)
    assert before is not None
    assert after is not None
    assert before != after

    assert _operated(first) is not None
    assert _operated(first) == _operated(first, second)
    assert _operated(second, first) == _operated(first)


def test_washer_frames_differ_in_remaining_time_and_progress() -> None:
    """Test the washer frames of these tests differing in time and progress."""
    running, later = parse_421f(WASHER_RUNNING), parse_421f(WASHER_A_MINUTE_LATER)
    assert running is not None
    assert later is not None

    assert running.remaining_minutes_total == 85
    assert later.remaining_minutes_total == 84
    assert (running.progress_pct, later.progress_pct) == (42, 43)
    assert running.operation_status == later.operation_status == "running"
    assert running.power_on is later.power_on is True
    assert running.smart_control_enabled is later.smart_control_enabled is True


def test_operated_state_remembers_temperature_behind_mode_icon() -> None:
    """Test Power Cool hiding a temperature not counting as a second change."""
    cooling = _operated(FRIDGE_IDLE, FRIDGE_POWER_COOL)

    assert cooling != _operated(FRIDGE_IDLE)
    assert cooling == _operated(FRIDGE_IDLE, FRIDGE_POWER_COOL, FRIDGE_POWER_COOL)
    assert _operated(FRIDGE_IDLE, FRIDGE_POWER_COOL, FRIDGE_IDLE) == _operated(
        FRIDGE_IDLE
    )


# --- Discovery: waiting for the missing frames ---------------------------------


@pytest.mark.parametrize(
    ("first", "serial_tail_grace", "later", "title", "serial_tail", "timeouts"),
    [
        pytest.param(
            FRIDGE_420C,
            SERIAL_TAIL_GRACE,
            [FRIDGE_IDLE_WITH_SCAN_RSP],
            "Samsung Refrigerator (231A)",
            "231A",
            [ADVERTISEMENT_WAIT_TIMEOUT],
            id="identity_then_status_with_scan_response",
        ),
        pytest.param(
            FRIDGE_420C_WITH_SCAN_RSP,
            SERIAL_TAIL_GRACE,
            [FRIDGE_IDLE],
            "Samsung Refrigerator (231A)",
            "231A",
            [ADVERTISEMENT_WAIT_TIMEOUT],
            id="identity_with_scan_response_then_status",
        ),
        pytest.param(
            FRIDGE_420C,
            0,
            [FRIDGE_IDLE],
            "Samsung Refrigerator",
            None,
            [ADVERTISEMENT_WAIT_TIMEOUT, 0],
            id="identity_then_status_after_grace_period",
        ),
        pytest.param(
            FRIDGE_420C,
            SERIAL_TAIL_GRACE,
            [SCAN_RSP, FRIDGE_IDLE],
            "Samsung Refrigerator (231A)",
            "231A",
            [ADVERTISEMENT_WAIT_TIMEOUT],
            id="identity_then_bare_scan_response_then_status",
        ),
        pytest.param(
            FRIDGE_420C,
            SERIAL_TAIL_GRACE,
            [FRIDGE_IDLE, FRIDGE_420C, SCAN_RSP],
            "Samsung Refrigerator (231A)",
            "231A",
            [ADVERTISEMENT_WAIT_TIMEOUT, SERIAL_TAIL_GRACE],
            id="identity_then_status_then_scan_response_within_grace_period",
        ),
        pytest.param(
            FRIDGE_IDLE,
            SERIAL_TAIL_GRACE,
            [SCAN_RSP],
            "Samsung Refrigerator (231A)",
            "231A",
            [SERIAL_TAIL_GRACE],
            id="status_then_bare_scan_response",
        ),
        pytest.param(
            FRIDGE_IDLE,
            SERIAL_TAIL_GRACE,
            [FRIDGE_420C, FRIDGE_DOOR_OPEN, FRIDGE_420C_WITH_SCAN_RSP],
            "Samsung Refrigerator (231A)",
            "231A",
            [SERIAL_TAIL_GRACE],
            id="status_then_frames_without_serial_then_scan_response",
        ),
    ],
)
async def test_bluetooth_discovery_waits_for_missing_frames(
    hass: HomeAssistant,
    first: bytes,
    serial_tail_grace: int,
    later: list[bytes],
    title: str,
    serial_tail: str | None,
    timeouts: list[int],
) -> None:
    """Test a discovery completing its title from advertisements heard later."""
    with (
        _flow_delay("ADVERTISEMENT_WAIT_TIMEOUT", ADVERTISEMENT_WAIT_TIMEOUT),
        _flow_delay("SERIAL_TAIL_GRACE", serial_tail_grace),
        _spy_on_listening() as spy,
    ):
        inject_service_info(hass, make_service_info(first))
        await _async_wait_for(spy.listening)
        await _async_deliver(hass, *later[:-1])
        # Not offered to the user as long as something is missing.
        assert _flows(hass) == []
        await _async_deliver(hass, later[-1])
        await _async_settle(hass)

    # First the status frame, then, for a shorter time, the serial number.
    assert spy.timeouts == timeouts
    flows = _flows(hass)
    assert len(flows) == 1
    assert flows[0]["step_id"] == "bluetooth_confirm"
    assert flows[0]["context"]["unique_id"] == FRIDGE_ADDRESS
    assert flows[0]["context"]["title_placeholders"] == {"name": title}
    result = await _async_show(hass, flows[0]["flow_id"])
    _assert_menu(result, "bluetooth_confirm", _placeholders(title))

    result = await _async_add(hass, flows[0]["flow_id"])

    _assert_entry(result, title=title, device_type=0x00, serial_tail=serial_tail)


async def test_bluetooth_discovery_gives_up_on_status_frame(
    hass: HomeAssistant,
) -> None:
    """Test an appliance of which only identity frames are heard."""
    with (
        _flow_delay("ADVERTISEMENT_WAIT_TIMEOUT", ADVERTISEMENT_WAIT_TIMEOUT),
        _flow_delay("SERIAL_TAIL_GRACE", SERIAL_TAIL_GRACE),
        _spy_on_listening() as spy,
    ):
        inject_service_info(hass, make_service_info(FRIDGE_420C))
        await _async_wait_for(spy.listening)
        inject_service_info(hass, make_service_info(SCAN_RSP))
        await _async_yield()
        assert _flows(hass) == []

        # The serial number being known does not shorten the wait for the type.
        _async_elapse(hass, SERIAL_TAIL_GRACE)
        await _async_yield()
        assert _flows(hass) == []

        _async_elapse(hass, ADVERTISEMENT_WAIT_TIMEOUT)
        await _async_settle(hass)

    # Without a type there is no second period: the title cannot get better.
    assert spy.timeouts == [ADVERTISEMENT_WAIT_TIMEOUT]
    flows = _flows(hass)
    assert len(flows) == 1
    assert flows[0]["context"]["title_placeholders"] == {
        "name": "Samsung Appliance (231A)"
    }
    result = await _async_show(hass, flows[0]["flow_id"])
    _assert_confirm_form(result, _placeholders("Samsung Appliance (231A)"))

    result = await _async_confirm(hass, flows[0]["flow_id"])

    _assert_entry(
        result, title="Samsung Appliance (231A)", device_type=None, serial_tail="231A"
    )


@pytest.mark.parametrize(
    ("first", "later", "timeouts"),
    [
        pytest.param(
            FRIDGE_IDLE,
            [FRIDGE_420C, FRIDGE_DOOR_OPEN],
            [SERIAL_TAIL_GRACE],
            id="status_first",
        ),
        pytest.param(
            FRIDGE_420C,
            [FRIDGE_IDLE, FRIDGE_420C],
            [ADVERTISEMENT_WAIT_TIMEOUT, SERIAL_TAIL_GRACE],
            id="identity_first",
        ),
    ],
)
async def test_bluetooth_discovery_gives_up_on_serial_tail_sooner(
    hass: HomeAssistant, first: bytes, later: list[bytes], timeouts: list[int]
) -> None:
    """Test a passive scanner, which never hears the serial number tail."""
    with (
        _flow_delay("ADVERTISEMENT_WAIT_TIMEOUT", ADVERTISEMENT_WAIT_TIMEOUT),
        _flow_delay("SERIAL_TAIL_GRACE", SERIAL_TAIL_GRACE),
        _spy_on_listening() as spy,
    ):
        inject_service_info(hass, make_service_info(first))
        await _async_wait_for(spy.listening)
        await _async_deliver(hass, *later)
        assert spy.timeouts == timeouts
        assert _flows(hass) == []

        # The type is known, so the short grace period is all that is left.
        _async_elapse(hass, SERIAL_TAIL_GRACE)
        await _async_settle(hass)

    assert spy.timeouts == timeouts
    flows = _flows(hass)
    assert len(flows) == 1
    assert flows[0]["step_id"] == "bluetooth_confirm"
    assert flows[0]["context"]["title_placeholders"] == {"name": "Samsung Refrigerator"}

    result = await _async_add(hass, flows[0]["flow_id"])

    _assert_entry(
        result, title="Samsung Refrigerator", device_type=0x00, serial_tail=None
    )


@pytest.mark.parametrize(
    ("raw_payload", "title", "device_type", "result_type", "user_input"),
    [
        pytest.param(
            FRIDGE_420C,
            "Samsung Appliance (231A)",
            None,
            FlowResultType.FORM,
            {},
            id="identity",
        ),
        pytest.param(
            FRIDGE_IDLE,
            "Samsung Refrigerator (231A)",
            0x00,
            FlowResultType.MENU,
            {"next_step_id": "add"},
            id="status",
        ),
    ],
)
async def test_bluetooth_discovery_frame_hidden_behind_scan_response(
    hass: HomeAssistant,
    raw_payload: bytes,
    title: str,
    device_type: int | None,
    result_type: FlowResultType,
    user_input: dict[str, str],
) -> None:
    """Test an active scanner whose parsed data only holds the scan response."""
    info = make_service_info(SCAN_RSP, raw=_raw_with_scan_response(raw_payload))
    assert info.manufacturer_data == {SAMSUNG_COMPANY_ID: SCAN_RSP}

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_BLUETOOTH}, data=info
    )

    # Only the status frame tells what the user could operate.
    assert result["type"] is result_type
    assert result["step_id"] == "bluetooth_confirm"
    assert result["description_placeholders"] == _placeholders(title)

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input=user_input
    )
    await hass.async_block_till_done()

    _assert_entry(result, title=title, device_type=device_type, serial_tail="231A")


async def test_confirm_listens_again_when_reopened_without_status_frame(
    hass: HomeAssistant,
) -> None:
    """Test opening a discovery of an appliance that is still not heard."""
    assert 0 < REOPEN_WAIT_TIMEOUT < ADVERTISEMENT_WAIT_TIMEOUT
    progressed = async_capture_events(hass, EVENT_DATA_ENTRY_FLOW_PROGRESSED)
    with (
        _flow_delay("ADVERTISEMENT_WAIT_TIMEOUT", ADVERTISEMENT_WAIT_TIMEOUT),
        _flow_delay("REOPEN_WAIT_TIMEOUT", REOPEN_WAIT_TIMEOUT),
        _spy_on_listening() as spy,
    ):
        discovery = hass.async_create_task(_async_start_discovery(hass, FRIDGE_420C))
        await _async_wait_for(spy.listening)
        # Nobody is looking at the discovery yet: it takes its time.
        _async_elapse(hass, REOPEN_WAIT_TIMEOUT)
        await _async_yield()
        assert not discovery.done()
        _async_elapse(hass, ADVERTISEMENT_WAIT_TIMEOUT)
        result = await discovery
        flow_id = result["flow_id"]
        _assert_confirm_form(result, _placeholders("Samsung Appliance"))
        # The discovery has just waited: its first step does not wait again.
        assert spy.timeouts == [ADVERTISEMENT_WAIT_TIMEOUT]

        spy.listening.clear()
        reopened = hass.async_create_task(_async_show(hass, flow_id))
        await _async_wait_for(spy.listening)
        await _async_deliver(hass, SCAN_RSP, FRIDGE_420C)
        assert not reopened.done()
        # Whoever opened the dialog is waiting for it to show something.
        assert spy.timeouts == [ADVERTISEMENT_WAIT_TIMEOUT, REOPEN_WAIT_TIMEOUT]
        _async_elapse(hass, REOPEN_WAIT_TIMEOUT)
        result = await reopened

    assert spy.timeouts == [ADVERTISEMENT_WAIT_TIMEOUT, REOPEN_WAIT_TIMEOUT]
    _assert_confirm_form(result, _placeholders("Samsung Appliance (231A)"))
    context = _flows(hass)[0]["context"]
    assert context["title_placeholders"] == {"name": "Samsung Appliance (231A)"}
    _assert_marked_confirm_only(context)
    # Whoever lists the discoveries is told about the better name.
    assert [event.data for event in progressed] == [
        {"handler": DOMAIN, "flow_id": flow_id, "refresh": True}
    ]

    # Nothing new is heard the next time, so nobody is told anything. The
    # dialog waits as briefly as before, however often it is opened.
    with (
        _flow_delay("ADVERTISEMENT_WAIT_TIMEOUT", ADVERTISEMENT_WAIT_TIMEOUT),
        _flow_delay("REOPEN_WAIT_TIMEOUT", REOPEN_WAIT_TIMEOUT),
        _spy_on_listening() as spy,
    ):
        reopened = hass.async_create_task(_async_show(hass, flow_id))
        await _async_wait_for(spy.listening)
        assert spy.timeouts == [REOPEN_WAIT_TIMEOUT]
        _async_elapse(hass, REOPEN_WAIT_TIMEOUT)
        result = await reopened
    assert spy.timeouts == [REOPEN_WAIT_TIMEOUT]
    _assert_confirm_form(result, _placeholders("Samsung Appliance (231A)"))
    assert len(progressed) == 1

    # Confirming does not wait for the appliance once more.
    with _spy_on_listening() as spy:
        result = await _async_confirm(hass, flow_id)
    assert spy.timeouts == []
    _assert_entry(
        result, title="Samsung Appliance (231A)", device_type=None, serial_tail="231A"
    )


@pytest.mark.parametrize(
    ("heard", "title", "serial_tail"),
    [
        pytest.param([FRIDGE_IDLE], "Samsung Refrigerator", None, id="status"),
        pytest.param(
            [SCAN_RSP, FRIDGE_420C, FRIDGE_DOOR_OPEN],
            "Samsung Refrigerator (231A)",
            "231A",
            id="scan_response_then_status",
        ),
    ],
)
async def test_confirm_offers_check_once_status_frame_is_heard(
    hass: HomeAssistant, heard: list[bytes], title: str, serial_tail: str | None
) -> None:
    """Test opening a discovery whose appliance is heard well by now."""
    result = await _async_start_discovery(hass, FRIDGE_420C)
    flow_id = result["flow_id"]
    _assert_confirm_form(result, _placeholders("Samsung Appliance"))
    _assert_marked_confirm_only(_flows(hass)[0]["context"])
    progressed = async_capture_events(hass, EVENT_DATA_ENTRY_FLOW_PROGRESSED)

    with (
        _flow_delay("REOPEN_WAIT_TIMEOUT", REOPEN_WAIT_TIMEOUT),
        _spy_on_listening() as spy,
    ):
        reopened = hass.async_create_task(_async_show(hass, flow_id))
        await _async_wait_for(spy.listening)
        await _async_deliver(hass, *heard)
        result = await reopened

    assert spy.timeouts[0] == REOPEN_WAIT_TIMEOUT
    _assert_menu(result, "bluetooth_confirm", _placeholders(title))
    context = _flows(hass)[0]["context"]
    assert context["title_placeholders"] == {"name": title}
    assert "confirm_only" not in context
    assert [event.data for event in progressed] == [
        {"handler": DOMAIN, "flow_id": flow_id, "refresh": True}
    ]

    result = await _async_add(hass, flow_id)

    _assert_entry(result, title=title, device_type=0x00, serial_tail=serial_tail)


async def test_confirm_offers_check_after_status_frame_was_heard(
    hass: HomeAssistant,
) -> None:
    """Test opening a discovery whose appliance sent a status frame meanwhile."""
    await _async_inject(hass, FRIDGE_420C)
    flow_id = _flows(hass)[0]["flow_id"]
    result = await _async_show(hass, flow_id)
    _assert_confirm_form(result, _placeholders("Samsung Appliance"))
    progressed = async_capture_events(hass, EVENT_DATA_ENTRY_FLOW_PROGRESSED)

    # No step of the flow is running when the status frame arrives, and what
    # Home Assistant remembers of the appliance afterwards is an identity
    # frame. The flow has heard both.
    await _async_inject(hass, FRIDGE_IDLE)
    await _async_inject(hass, FRIDGE_420C)
    with (
        _flow_delay("REOPEN_WAIT_TIMEOUT", REOPEN_WAIT_TIMEOUT),
        _spy_on_listening() as spy,
    ):
        result = await _async_show(hass, flow_id)

    # The dialog has what it needs: whoever opens it does not wait.
    assert spy.timeouts == []
    _assert_menu(result, "bluetooth_confirm", _placeholders("Samsung Refrigerator"))
    context = _flows(hass)[0]["context"]
    assert context["title_placeholders"] == {"name": "Samsung Refrigerator"}
    assert "confirm_only" not in context
    assert [event.data for event in progressed] == [
        {"handler": DOMAIN, "flow_id": flow_id, "refresh": True}
    ]
    # Opening it once more tells nobody anything new.
    await _async_show(hass, flow_id)
    assert len(progressed) == 1

    result = await _async_start_check(hass, flow_id)
    _assert_progress(
        result, "verify_refrigerator", _placeholders("Samsung Refrigerator")
    )
    check = _check_task(hass, flow_id)
    await _async_deliver(hass, FRIDGE_420C, FRIDGE_IDLE, FRIDGE_420C, FRIDGE_DOOR_OPEN)
    result = await _async_finish_check(hass, flow_id, check)
    _assert_entry(
        result, title="Samsung Refrigerator", device_type=0x00, serial_tail=None
    )


# --- Discovery: what is not an appliance ---------------------------------------


@pytest.mark.parametrize(
    ("payload", "kwargs"),
    [
        pytest.param(SAMSUNG_TV_4204, {}, id="tv_4204"),
        pytest.param(SAMSUNG_TV_4204 + SCAN_RSP, {}, id="tv_4204_with_scan_response"),
        pytest.param(GALAXY_BUDS_4209, {}, id="galaxy_buds_4209"),
        pytest.param(BINARY_MN_ID_420C, {}, id="identity_with_binary_mn_id"),
        pytest.param(FRIDGE_420C[:20], {}, id="truncated_identity"),
        pytest.param(bytes.fromhex("420c"), {}, id="identity_prefix_only"),
        pytest.param(SCAN_RSP, {}, id="bare_scan_response"),
        pytest.param(
            SCAN_RSP,
            {"raw": _raw_with_scan_response(SAMSUNG_TV_4204)},
            id="tv_hidden_behind_scan_response",
        ),
        pytest.param(
            SCAN_RSP,
            {
                "raw": _samsung_ad(FRIDGE_IDLE, UNRELATED_COMPANY_ID)
                + _samsung_ad(SCAN_RSP)
            },
            id="status_bytes_of_other_company_in_raw_data",
        ),
        pytest.param(bytes.fromhex("421f"), {}, id="status_prefix_only"),
        pytest.param(bytes.fromhex("421f00"), {}, id="truncated_status"),
        pytest.param(bytes.fromhex("42"), {}, id="one_byte"),
        pytest.param(bytes.fromhex("1f42000004010301"), {}, id="garbage"),
        pytest.param(b"\xff" * 24, {}, id="padding_only"),
        pytest.param(b"", {}, id="empty_payload"),
        pytest.param(None, {}, id="no_manufacturer_data"),
        pytest.param(
            FRIDGE_IDLE, {"company_id": UNRELATED_COMPANY_ID}, id="unrelated_company_id"
        ),
        pytest.param(
            FRIDGE_420C,
            {"company_id": UNRELATED_COMPANY_ID},
            id="identity_bytes_of_unrelated_company_id",
        ),
    ],
)
async def test_bluetooth_discovery_not_supported(
    hass: HomeAssistant, payload: bytes | None, kwargs: dict[str, Any]
) -> None:
    """Test discovery of something that is not a Samsung appliance at all."""
    with (
        _flow_delay("ADVERTISEMENT_WAIT_TIMEOUT", ADVERTISEMENT_WAIT_TIMEOUT),
        _flow_delay("SERIAL_TAIL_GRACE", SERIAL_TAIL_GRACE),
        _spy_on_listening() as spy,
    ):
        result = await _async_start_discovery(hass, payload, **kwargs)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "not_supported"
    # It is turned down at once: no later frame could make it an appliance.
    assert spy.timeouts == []
    assert _flows(hass) == []
    assert hass.config_entries.async_entries(DOMAIN) == []


@pytest.mark.parametrize(
    ("payload", "kwargs"),
    [
        pytest.param(OTHER_420C, {}, id="identity"),
        pytest.param(OTHER_420C + SCAN_RSP, {}, id="identity_with_scan_response"),
        pytest.param(
            SCAN_RSP,
            {"raw": _raw_with_scan_response(OTHER_420C)},
            id="identity_hidden_behind_scan_response",
        ),
    ],
)
async def test_bluetooth_discovery_of_other_identity_without_status_frame(
    hass: HomeAssistant,
    listeners: list[MagicMock],
    payload: bytes,
    kwargs: dict[str, Any],
) -> None:
    """Test an identity frame of another product that no status frame follows."""
    with (
        _flow_delay("ADVERTISEMENT_WAIT_TIMEOUT", ADVERTISEMENT_WAIT_TIMEOUT),
        _flow_delay("SERIAL_TAIL_GRACE", SERIAL_TAIL_GRACE),
        _spy_on_listening() as spy,
    ):
        discovery = hass.async_create_task(
            _async_start_discovery(hass, payload, **kwargs)
        )
        await _async_wait_for(spy.listening)

        # More frames of the same kind do not make it an appliance.
        await _async_deliver(hass, OTHER_420C + SCAN_RSP, SCAN_RSP, OTHER_420C)
        _async_elapse(hass, SERIAL_TAIL_GRACE)
        await _async_yield()
        assert not discovery.done()
        assert _flows(hass) == []

        listeners[0].assert_not_called()
        _async_elapse(hass, ADVERTISEMENT_WAIT_TIMEOUT)
        result = await discovery

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "not_supported"
    assert spy.timeouts == [ADVERTISEMENT_WAIT_TIMEOUT]
    # The flow that turned the device down no longer listens to it.
    assert len(listeners) == 1
    listeners[0].assert_called_once_with()
    assert _flows(hass) == []
    assert hass.config_entries.async_entries(DOMAIN) == []


@pytest.mark.parametrize(
    ("first", "later", "title", "serial_tail", "timeouts"),
    [
        pytest.param(
            OTHER_420C,
            [FRIDGE_IDLE],
            "Samsung Refrigerator",
            None,
            [ADVERTISEMENT_WAIT_TIMEOUT, 0],
            id="status",
        ),
        pytest.param(
            OTHER_420C + SCAN_RSP,
            [OTHER_420C, FRIDGE_DOOR_OPEN],
            "Samsung Refrigerator (231A)",
            "231A",
            [ADVERTISEMENT_WAIT_TIMEOUT],
            id="identity_with_scan_response_then_status",
        ),
        pytest.param(
            OTHER_420C,
            [SCAN_RSP, WASHER_RUNNING + SCAN_RSP],
            "Samsung Washer (231A)",
            "231A",
            [ADVERTISEMENT_WAIT_TIMEOUT],
            id="status_with_scan_response",
        ),
    ],
)
async def test_bluetooth_discovery_of_other_identity_then_status_frame(
    hass: HomeAssistant,
    first: bytes,
    later: list[bytes],
    title: str,
    serial_tail: str | None,
    timeouts: list[int],
) -> None:
    """Test a status frame vouching for a device whose identity frame did not."""
    with (
        _flow_delay("ADVERTISEMENT_WAIT_TIMEOUT", ADVERTISEMENT_WAIT_TIMEOUT),
        _spy_on_listening() as spy,
    ):
        discovery = hass.async_create_task(_async_start_discovery(hass, first))
        await _async_wait_for(spy.listening)
        assert not discovery.done()
        await _async_deliver(hass, *later)
        result = await discovery

    assert spy.timeouts == timeouts
    _assert_menu(result, "bluetooth_confirm", _placeholders(title))
    assert _flows(hass)[0]["context"]["title_placeholders"] == {"name": title}

    result = await _async_add(hass, result["flow_id"])

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == title
    assert result["data"][CONF_SERIAL_TAIL] == serial_tail
    assert result["result"].unique_id == FRIDGE_ADDRESS
    assert result["result"].state is ConfigEntryState.LOADED


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(FRIDGE_IDLE_WITH_SCAN_RSP, id="status"),
        pytest.param(FRIDGE_420C, id="identity"),
        pytest.param(SAMSUNG_TV_4204, id="unsupported_frame"),
    ],
)
async def test_bluetooth_discovery_already_configured(
    hass: HomeAssistant, payload: bytes
) -> None:
    """Test discovery of an appliance that is already set up."""
    entry = _mock_entry(FRIDGE_ADDRESS)
    entry.add_to_hass(hass)

    result = await _async_start_discovery(hass, payload)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert hass.config_entries.async_entries(DOMAIN) == [entry]
    assert entry.title == "Samsung Oven"
    assert entry.data == {CONF_DEVICE_TYPE: 0x51, CONF_SERIAL_TAIL: None}


async def test_bluetooth_discovery_ignored(hass: HomeAssistant) -> None:
    """Test discovery of an appliance the user chose to ignore."""
    _mock_entry(FRIDGE_ADDRESS, source=SOURCE_IGNORE).add_to_hass(hass)

    result = await _async_start_discovery(hass, FRIDGE_IDLE_WITH_SCAN_RSP)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert _flows(hass) == []


async def test_bluetooth_discovery_already_in_progress(hass: HomeAssistant) -> None:
    """Test a second discovery of an appliance whose flow awaits the user."""
    result = await _async_start_discovery(hass, FRIDGE_IDLE)
    assert result["type"] is FlowResultType.MENU

    second = await _async_start_discovery(hass, FRIDGE_420C_WITH_SCAN_RSP)

    assert second["type"] is FlowResultType.ABORT
    assert second["reason"] == "already_in_progress"
    flows = _flows(hass)
    assert len(flows) == 1
    assert flows[0]["flow_id"] == result["flow_id"]

    # The same appliance on another address is a discovery of its own.
    other = await _async_start_discovery(hass, FRIDGE_IDLE, address=WASHER_ADDRESS)
    assert other["type"] is FlowResultType.MENU
    assert len(_flows(hass)) == 2


async def test_bluetooth_discovery_already_in_progress_while_waiting(
    hass: HomeAssistant,
) -> None:
    """Test a second discovery while the first one still waits for frames."""
    with (
        _flow_delay("ADVERTISEMENT_WAIT_TIMEOUT", ADVERTISEMENT_WAIT_TIMEOUT),
        _spy_on_listening() as spy,
    ):
        inject_service_info(hass, make_service_info(FRIDGE_420C))
        await _async_wait_for(spy.listening)
        assert _flows(hass) == []

        second = await _async_start_discovery(hass, FRIDGE_IDLE)
        assert second["type"] is FlowResultType.ABORT
        assert second["reason"] == "already_in_progress"

        inject_service_info(hass, make_service_info(FRIDGE_IDLE))
        await _async_settle(hass)

    flows = _flows(hass)
    assert len(flows) == 1
    assert flows[0]["context"]["title_placeholders"] == {"name": "Samsung Refrigerator"}


async def test_bluetooth_discovery_already_in_progress_while_checking(
    hass: HomeAssistant,
) -> None:
    """Test a second discovery while the first one checks the appliance."""
    result = await _async_start_discovery(hass, FRIDGE_IDLE)
    flow_id = result["flow_id"]
    await _async_start_check(hass, flow_id)
    check = _check_task(hass, flow_id)

    second = await _async_start_discovery(hass, FRIDGE_DOOR_OPEN)

    assert second["type"] is FlowResultType.ABORT
    assert second["reason"] == "already_in_progress"
    assert not check.done()
    assert [flow["flow_id"] for flow in _flows(hass)] == [flow_id]
    await _async_time_out(hass, flow_id, check)


async def test_bluetooth_discovery_of_appliance_added_while_waiting(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Test the appliance being added by hand while its discovery still waits."""
    with (
        _flow_delay("SERIAL_TAIL_GRACE", SERIAL_TAIL_GRACE),
        _spy_on_listening() as spy,
    ):
        inject_service_info(hass, make_service_info(FRIDGE_IDLE))
        await _async_wait_for(spy.listening)
        # The discovery has not shown a step yet. Home Assistant only ends the
        # flows that have when their appliance gets a config entry.
        assert _flows(hass) == []
        waiting = hass.config_entries.flow.async_progress_by_handler(
            DOMAIN, include_uninitialized=True
        )
        assert [flow["context"]["source"] for flow in waiting] == [SOURCE_BLUETOOTH]

        result = await _async_start_user_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], user_input={CONF_ADDRESS: FRIDGE_ADDRESS}
        )
        result = await _async_add(hass, result["flow_id"])
        entry = _assert_entry(
            result,
            title="Samsung Refrigerator",
            device_type=0x00,
            serial_tail=None,
            source=SOURCE_USER,
        )

        _async_elapse(hass, SERIAL_TAIL_GRACE)
        await _async_settle(hass)

    assert spy.timeouts == [SERIAL_TAIL_GRACE]
    # The discovery ended instead of offering the appliance a second time.
    assert (
        hass.config_entries.flow.async_progress_by_handler(
            DOMAIN, include_uninitialized=True
        )
        == []
    )
    assert hass.config_entries.async_entries(DOMAIN) == [entry]
    assert entry.state is ConfigEntryState.LOADED
    assert _errors(caplog) == []


# --- Discovery through the manifest matchers -----------------------------------


@pytest.mark.parametrize("connectable", [False, True])
@pytest.mark.parametrize(
    ("payload", "title"),
    [
        pytest.param(FRIDGE_IDLE, "Samsung Refrigerator", id="status"),
        pytest.param(
            FRIDGE_IDLE_WITH_SCAN_RSP,
            "Samsung Refrigerator (231A)",
            id="status_with_scan_response",
        ),
        pytest.param(FRIDGE_420C, "Samsung Appliance", id="identity"),
        pytest.param(
            FRIDGE_420C_WITH_SCAN_RSP,
            "Samsung Appliance (231A)",
            id="identity_with_scan_response",
        ),
        pytest.param(WASHER_RUNNING, "Samsung Washer", id="washer"),
        pytest.param(HOOD_STATUS, "Samsung Hood", id="hood"),
    ],
)
async def test_manifest_matchers_start_discovery(
    hass: HomeAssistant, payload: bytes, title: str, connectable: bool
) -> None:
    """Test an advertisement heard by a scanner starting a discovery flow."""
    await _async_inject(hass, payload, connectable=connectable)

    flows = _flows(hass)
    assert len(flows) == 1
    assert flows[0]["step_id"] == "bluetooth_confirm"
    assert flows[0]["context"]["source"] == SOURCE_BLUETOOTH
    assert flows[0]["context"]["unique_id"] == FRIDGE_ADDRESS
    assert flows[0]["context"]["title_placeholders"] == {"name": title}


@pytest.mark.parametrize(
    ("payload", "kwargs"),
    [
        pytest.param(SAMSUNG_TV_4204, {}, id="tv_4204"),
        pytest.param(GALAXY_BUDS_4209, {}, id="galaxy_buds_4209"),
        pytest.param(OTHER_420C, {}, id="identity_of_other_product"),
        pytest.param(SCAN_RSP, {}, id="bare_scan_response"),
        pytest.param(bytes.fromhex("421f00"), {}, id="truncated_status"),
        pytest.param(
            FRIDGE_IDLE, {"company_id": UNRELATED_COMPANY_ID}, id="unrelated_company_id"
        ),
        pytest.param(None, {}, id="no_manufacturer_data"),
    ],
)
async def test_manifest_matchers_ignore_other_devices(
    hass: HomeAssistant, payload: bytes | None, kwargs: dict[str, Any]
) -> None:
    """Test an advertisement of another product not leaving a flow behind."""
    await _async_inject(hass, payload, **kwargs)

    assert _flows(hass) == []
    assert hass.config_entries.async_entries(DOMAIN) == []


@pytest.mark.parametrize(
    ("payload", "kwargs"),
    [
        pytest.param(SAMSUNG_TV_4204, {}, id="tv_4204"),
        pytest.param(SAMSUNG_TV_4204 + SCAN_RSP, {}, id="tv_4204_with_scan_response"),
        pytest.param(GALAXY_BUDS_4209, {}, id="galaxy_buds_4209"),
        pytest.param(SCAN_RSP, {}, id="bare_scan_response"),
        pytest.param(bytes.fromhex("1f42000004010301"), {}, id="garbage"),
        pytest.param(b"\xff" * 24, {}, id="padding_only"),
        pytest.param(
            FRIDGE_IDLE, {"company_id": UNRELATED_COMPANY_ID}, id="unrelated_company_id"
        ),
        pytest.param(None, {}, id="no_manufacturer_data"),
    ],
)
async def test_manifest_matchers_never_start_flow_for_other_products(
    hass: HomeAssistant, payload: bytes | None, kwargs: dict[str, Any]
) -> None:
    """Test Home Assistant not even asking the flow about other products."""
    with patch.object(SamsungBleConfigFlow, "async_step_bluetooth") as step:
        await _async_inject(hass, payload, **kwargs)
        await _async_inject(hass, payload, connectable=True, **kwargs)

    step.assert_not_called()
    assert _flows(hass) == []


async def test_manifest_matchers_only_start_supported_devices(
    hass: HomeAssistant,
) -> None:
    """Test a refrigerator being discovered next to a TV and earbuds."""
    await _async_inject(hass, SAMSUNG_TV_4204, address=TV_ADDRESS)
    await _async_inject(hass, GALAXY_BUDS_4209, address=BUDS_ADDRESS)
    await _async_inject(hass, FRIDGE_IDLE, connectable=False)

    flows = _flows(hass)
    assert len(flows) == 1
    assert flows[0]["step_id"] == "bluetooth_confirm"
    assert flows[0]["context"]["unique_id"] == FRIDGE_ADDRESS


async def test_manifest_matchers_discover_status_frame_after_other_identity(
    hass: HomeAssistant,
) -> None:
    """Test an appliance whose identity frame does not qualify, heard first."""
    # A status frame is only ever sent by an appliance, whatever manufacturer
    # id its identity frame carries. Home Assistant reports an address once, so
    # the flow has to wait for the status frame instead of turning the identity
    # frame down.
    with (
        _flow_delay("ADVERTISEMENT_WAIT_TIMEOUT", ADVERTISEMENT_WAIT_TIMEOUT),
        _spy_on_listening() as spy,
    ):
        inject_service_info(hass, make_service_info(OTHER_420C))
        await _async_wait_for(spy.listening)
        assert _flows(hass) == []

        inject_service_info(hass, make_service_info(FRIDGE_IDLE))
        await _async_settle(hass)

    flows = _flows(hass)
    assert len(flows) == 1
    assert flows[0]["step_id"] == "bluetooth_confirm"
    assert flows[0]["context"]["unique_id"] == FRIDGE_ADDRESS
    assert flows[0]["context"]["title_placeholders"] == {"name": "Samsung Refrigerator"}
    result = await _async_show(hass, flows[0]["flow_id"])
    _assert_menu(result, "bluetooth_confirm", _placeholders("Samsung Refrigerator"))

    result = await _async_add(hass, flows[0]["flow_id"])

    _assert_entry(
        result, title="Samsung Refrigerator", device_type=0x00, serial_tail=None
    )


async def test_manifest_matchers_drop_other_identity_without_status_frame(
    hass: HomeAssistant,
) -> None:
    """Test another product's identity frame that no status frame follows."""
    with (
        _flow_delay("ADVERTISEMENT_WAIT_TIMEOUT", ADVERTISEMENT_WAIT_TIMEOUT),
        _spy_on_listening() as spy,
    ):
        inject_service_info(hass, make_service_info(OTHER_420C + SCAN_RSP))
        await _async_wait_for(spy.listening)
        _async_elapse(hass, ADVERTISEMENT_WAIT_TIMEOUT)
        await _async_settle(hass)

    assert spy.timeouts == [ADVERTISEMENT_WAIT_TIMEOUT]
    assert _flows(hass) == []
    assert hass.config_entries.async_entries(DOMAIN) == []


async def test_manifest_matchers_discover_status_frame_before_other_identity(
    hass: HomeAssistant,
) -> None:
    """Test an appliance whose identity frame does not qualify, heard last."""
    await _async_inject(hass, FRIDGE_IDLE)
    await _async_inject(hass, OTHER_420C)

    flows = _flows(hass)
    assert len(flows) == 1
    assert flows[0]["step_id"] == "bluetooth_confirm"
    assert flows[0]["context"]["title_placeholders"] == {"name": "Samsung Refrigerator"}


async def test_discovered_appliance_sets_up(hass: HomeAssistant) -> None:
    """Test the whole path from an advertisement to a loaded config entry."""
    await _async_inject(hass, FRIDGE_IDLE_WITH_SCAN_RSP, connectable=False)
    await _async_inject(hass, FRIDGE_420C, connectable=False)

    flows = _flows(hass)
    assert len(flows) == 1
    assert flows[0]["step_id"] == "bluetooth_confirm"

    result = await _async_add(hass, flows[0]["flow_id"])

    entry = _assert_entry(
        result,
        title="Samsung Refrigerator (231A)",
        device_type=0x00,
        serial_tail="231A",
    )

    # The appliance keeps broadcasting; it is not discovered a second time.
    await _async_inject(hass, FRIDGE_420C, connectable=False)
    await _async_inject(hass, FRIDGE_DOOR_OPEN_WITH_SCAN_RSP, connectable=False)

    assert _flows(hass) == []
    assert hass.config_entries.async_entries(DOMAIN) == [entry]
    assert entry.state is ConfigEntryState.LOADED
    devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert len(devices) == 1
    assert (dr.CONNECTION_BLUETOOTH, FRIDGE_ADDRESS) in devices[0].connections

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED


# --- The user step: which appliances are listed --------------------------------


async def test_user_step_no_devices(hass: HomeAssistant) -> None:
    """Test the user step when nothing is advertising."""
    with _spy_on_scan() as spy:
        result = await _async_start_user_flow(hass)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_devices_found"
    assert len(spy.cancels) == 1
    spy.cancels[0].assert_called_once_with()


@pytest.mark.parametrize(
    ("payload", "kwargs"),
    [
        pytest.param(SAMSUNG_TV_4204, {}, id="tv_4204"),
        pytest.param(GALAXY_BUDS_4209, {}, id="galaxy_buds_4209"),
        pytest.param(OTHER_420C, {}, id="identity_of_other_product"),
        pytest.param(SCAN_RSP, {}, id="bare_scan_response"),
        pytest.param(bytes.fromhex("421f00"), {}, id="truncated_status"),
        pytest.param(
            FRIDGE_IDLE, {"company_id": UNRELATED_COMPANY_ID}, id="unrelated_company_id"
        ),
        pytest.param(None, {}, id="no_manufacturer_data"),
    ],
)
async def test_user_step_only_unsupported_devices(
    hass: HomeAssistant, payload: bytes | None, kwargs: dict[str, Any]
) -> None:
    """Test the user step when only other products are advertising."""
    await _async_inject(hass, payload, **kwargs)

    result = await _async_start_user_flow(hass)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_devices_found"


async def test_user_step_only_configured_devices(hass: HomeAssistant) -> None:
    """Test the user step when every appliance in range is already set up."""
    _mock_entry(OVEN_ADDRESS).add_to_hass(hass)
    await _async_inject(hass, OVEN_COOKING, address=OVEN_ADDRESS)

    result = await _async_start_user_flow(hass)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_devices_found"


async def test_user_step_lists_supported_unconfigured_appliances(
    hass: HomeAssistant,
) -> None:
    """Test the picker and setting up the appliance chosen from it."""
    oven = _mock_entry(OVEN_ADDRESS)
    oven.add_to_hass(hass)
    await _async_inject(hass, FRIDGE_IDLE_WITH_SCAN_RSP)
    await _async_inject(hass, WASHER_RUNNING, address=WASHER_ADDRESS, connectable=True)
    await _async_inject(hass, SAMSUNG_TV_4204, address=TV_ADDRESS)
    await _async_inject(hass, GALAXY_BUDS_4209, address=BUDS_ADDRESS)
    await _async_inject(hass, OVEN_COOKING, address=OVEN_ADDRESS)
    await _async_inject(
        hass, FRIDGE_IDLE, address=UNRELATED_ADDRESS, company_id=UNRELATED_COMPANY_ID
    )
    await _async_inject(hass, None, address=SILENT_ADDRESS)
    # Home Assistant knows all of them, whoever made them.
    assert {
        info.address
        for info in bluetooth.async_discovered_service_info(hass, connectable=False)
    } == {
        FRIDGE_ADDRESS,
        WASHER_ADDRESS,
        TV_ADDRESS,
        BUDS_ADDRESS,
        OVEN_ADDRESS,
        UNRELATED_ADDRESS,
        SILENT_ADDRESS,
    }
    washer_label = _label("Samsung Washer", WASHER_ADDRESS)

    result = await _async_start_user_flow(hass)

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert not result.get("errors")
    assert _choices(result) == {
        FRIDGE_ADDRESS: FRIDGE_LABEL,
        WASHER_ADDRESS: washer_label,
    }

    with pytest.raises(InvalidData):
        await hass.config_entries.flow.async_configure(
            result["flow_id"], user_input={CONF_ADDRESS: TV_ADDRESS}
        )
    with pytest.raises(InvalidData):
        await hass.config_entries.flow.async_configure(
            result["flow_id"], user_input={CONF_ADDRESS: OVEN_ADDRESS}
        )

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input={CONF_ADDRESS: FRIDGE_ADDRESS}
    )

    # Choosing an appliance does not add it yet.
    _assert_menu(
        result, "bluetooth_confirm", _placeholders("Samsung Refrigerator (231A)")
    )
    assert hass.config_entries.async_entries(DOMAIN) == [oven]

    result = await _async_add(hass, result["flow_id"])

    entry = _assert_entry(
        result,
        title="Samsung Refrigerator (231A)",
        device_type=0x00,
        serial_tail="231A",
        source=SOURCE_USER,
    )
    assert hass.config_entries.async_entries(DOMAIN) == [oven, entry]

    # The refrigerator is set up now, so only the washer is left to pick.
    result = await _async_start_user_flow(hass)

    assert result["type"] is FlowResultType.FORM
    assert _choices(result) == {WASHER_ADDRESS: washer_label}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input={CONF_ADDRESS: WASHER_ADDRESS}
    )
    _assert_menu(
        result,
        "bluetooth_confirm",
        _placeholders("Samsung Washer", address=WASHER_ADDRESS),
    )
    result = await _async_add(hass, result["flow_id"])

    _assert_entry(
        result,
        title="Samsung Washer",
        device_type=0x20,
        serial_tail=None,
        address=WASHER_ADDRESS,
        source=SOURCE_USER,
    )


async def test_user_step_lists_strongest_signal_first(hass: HomeAssistant) -> None:
    """Test the picker starting with the appliance that is probably the user's."""
    await _async_inject(hass, WASHER_RUNNING, address=WASHER_ADDRESS, rssi=-70)
    await _async_inject(hass, OVEN_COOKING, address=OVEN_ADDRESS, rssi=-93)
    await _async_inject(hass, FRIDGE_IDLE_WITH_SCAN_RSP, rssi=-45)
    await _async_inject(hass, AIR_PURIFIER_ON, address=NEIGHBOR_ADDRESS, rssi=-70)

    result = await _async_start_user_flow(hass)

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    # Appliances that are heard equally well stay in the order they were found.
    assert list(_choices(result).items()) == [
        (FRIDGE_ADDRESS, _label("Samsung Refrigerator (231A)", rssi=-45)),
        (WASHER_ADDRESS, _label("Samsung Washer", WASHER_ADDRESS, -70)),
        (NEIGHBOR_ADDRESS, _label("Samsung Air Purifier", NEIGHBOR_ADDRESS, -70)),
        (OVEN_ADDRESS, _label("Samsung Oven", OVEN_ADDRESS, -93)),
    ]


async def test_user_step_lists_appliance_without_signal_strength_last(
    hass: HomeAssistant,
) -> None:
    """Test an appliance of which no signal strength is known."""
    infos = [
        _service_info_without_reception(WASHER_RUNNING, WASHER_ADDRESS),
        make_service_info(FRIDGE_IDLE, rssi=-99),
    ]
    with patch.object(bluetooth, "async_discovered_service_info", return_value=infos):
        result = await _async_start_user_flow(hass)

    assert result["type"] is FlowResultType.FORM
    choices = _choices(result)
    assert list(choices) == [FRIDGE_ADDRESS, WASHER_ADDRESS]
    assert choices[FRIDGE_ADDRESS] == _label("Samsung Refrigerator", rssi=-99)
    assert choices[WASHER_ADDRESS].startswith("Samsung Washer (")
    assert choices[WASHER_ADDRESS].endswith(f", {WASHER_ADDRESS})")

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input={CONF_ADDRESS: WASHER_ADDRESS}
    )

    _assert_menu(
        result,
        "bluetooth_confirm",
        _placeholders(
            "Samsung Washer", address=WASHER_ADDRESS, rssi="?", scanner="?", age="?"
        ),
    )
    result = await _async_add(hass, result["flow_id"])
    _assert_entry(
        result,
        title="Samsung Washer",
        device_type=0x20,
        serial_tail=None,
        address=WASHER_ADDRESS,
        source=SOURCE_USER,
    )


async def test_user_step_shows_how_chosen_appliance_is_received(
    hass: HomeAssistant, add_scanner: AddScanner
) -> None:
    """Test the menu after the picker naming the scanner that hears best."""
    kitchen = add_scanner(KITCHEN_PROXY, "Kitchen proxy")
    garage = add_scanner(GARAGE_PROXY, "Garage proxy")
    garage.hear(FRIDGE_IDLE_WITH_SCAN_RSP, rssi=-92)
    kitchen.hear(FRIDGE_IDLE_WITH_SCAN_RSP, rssi=-55)
    await _async_settle(hass)

    result = await _async_start_user_flow(hass)
    assert _choices(result) == {
        FRIDGE_ADDRESS: _label("Samsung Refrigerator (231A)", rssi=-55)
    }
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input={CONF_ADDRESS: FRIDGE_ADDRESS}
    )

    _assert_menu(
        result,
        "bluetooth_confirm",
        _placeholders("Samsung Refrigerator (231A)", rssi="-55", scanner=kitchen.name),
    )


# --- The user step: what happens after choosing --------------------------------


@pytest.mark.parametrize(
    ("payload", "title", "device_type", "serial_tail"),
    [
        pytest.param(
            FRIDGE_IDLE_WITH_SCAN_RSP,
            "Samsung Refrigerator (231A)",
            0x00,
            "231A",
            id="status_with_scan_response",
        ),
        pytest.param(FRIDGE_IDLE, "Samsung Refrigerator", 0x00, None, id="status"),
        pytest.param(WASHER_RUNNING, "Samsung Washer", 0x20, None, id="washer"),
    ],
)
async def test_user_step_offers_check(
    hass: HomeAssistant,
    payload: bytes,
    title: str,
    device_type: int,
    serial_tail: str | None,
) -> None:
    """Test how an appliance that can be checked is listed and set up."""
    await _async_inject(hass, payload)

    result = await _async_start_user_flow(hass)

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert _choices(result) == {FRIDGE_ADDRESS: _label(title)}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input={CONF_ADDRESS: FRIDGE_ADDRESS}
    )

    _assert_menu(result, "bluetooth_confirm", _placeholders(title))
    assert hass.config_entries.async_entries(DOMAIN) == []

    result = await _async_add(hass, result["flow_id"])

    _assert_entry(
        result,
        title=title,
        device_type=device_type,
        serial_tail=serial_tail,
        source=SOURCE_USER,
    )


@pytest.mark.parametrize(
    ("payload", "kwargs", "title", "device_type", "serial_tail"),
    [
        pytest.param(FRIDGE_420C, {}, "Samsung Appliance", None, None, id="identity"),
        pytest.param(
            FRIDGE_420C_WITH_SCAN_RSP,
            {},
            "Samsung Appliance (231A)",
            None,
            "231A",
            id="identity_with_scan_response",
        ),
        pytest.param(
            SCAN_RSP,
            {"raw": _raw_with_scan_response(FRIDGE_420C)},
            "Samsung Appliance (231A)",
            None,
            "231A",
            id="identity_hidden_behind_scan_response",
        ),
        pytest.param(
            UNKNOWN_TYPE_STATUS, {}, "Samsung Appliance", 0x99, None, id="unknown_type"
        ),
        pytest.param(HOOD_STATUS, {}, "Samsung Hood", 0x78, None, id="hood"),
    ],
)
async def test_user_step_without_check(
    hass: HomeAssistant,
    payload: bytes,
    kwargs: dict[str, Any],
    title: str,
    device_type: int | None,
    serial_tail: str | None,
) -> None:
    """Test how an appliance that cannot be checked is listed and set up."""
    await _async_inject(hass, payload, **kwargs)

    result = await _async_start_user_flow(hass)

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert _choices(result) == {FRIDGE_ADDRESS: _label(title)}
    flow_id = result["flow_id"]

    result = await hass.config_entries.flow.async_configure(
        flow_id, user_input={CONF_ADDRESS: FRIDGE_ADDRESS}
    )

    _assert_confirm_form(result, _placeholders(title))
    assert result["flow_id"] == flow_id
    assert hass.config_entries.async_entries(DOMAIN) == []

    result = await _async_confirm(hass, flow_id)

    _assert_entry(
        result,
        title=title,
        device_type=device_type,
        serial_tail=serial_tail,
        source=SOURCE_USER,
    )


async def test_user_step_checks_chosen_appliance(hass: HomeAssistant) -> None:
    """Test the check of an appliance that was picked by hand."""
    await _async_inject(hass, FRIDGE_IDLE_WITH_SCAN_RSP)
    assert len(_flows(hass)) == 1
    result = await _async_start_user_flow(hass)
    flow_id = result["flow_id"]
    result = await hass.config_entries.flow.async_configure(
        flow_id, user_input={CONF_ADDRESS: FRIDGE_ADDRESS}
    )
    shown = _placeholders("Samsung Refrigerator (231A)")
    _assert_menu(result, "bluetooth_confirm", shown)

    result = await _async_start_check(hass, flow_id)

    _assert_progress(result, "verify_refrigerator", shown)
    check = _check_task(hass, flow_id)
    await _async_deliver(hass, FRIDGE_420C, FRIDGE_IDLE, FRIDGE_420C)
    assert not check.done()
    await _async_deliver(hass, FRIDGE_DOOR_OPEN)

    result = await _async_finish_check(hass, flow_id, check)
    entry = _assert_entry(
        result,
        title="Samsung Refrigerator (231A)",
        device_type=0x00,
        serial_tail="231A",
        source=SOURCE_USER,
    )
    assert hass.config_entries.async_entries(DOMAIN) == [entry]
    # The discovery of the same appliance is of no use any more.
    assert _flows(hass) == []


async def test_user_step_failed_check_can_be_overruled(hass: HomeAssistant) -> None:
    """Test a hand-picked appliance that was not seen being operated."""
    await _async_inject(hass, WASHER_RUNNING, address=WASHER_ADDRESS, rssi=-81)
    result = await _async_start_user_flow(hass)
    flow_id = result["flow_id"]
    await hass.config_entries.flow.async_configure(
        flow_id, user_input={CONF_ADDRESS: WASHER_ADDRESS}
    )
    shown = _placeholders("Samsung Washer", address=WASHER_ADDRESS, rssi="-81")

    result = await _async_start_check(hass, flow_id)
    _assert_progress(result, "verify_laundry", shown)
    check = _check_task(hass, flow_id)
    await _async_deliver(
        hass,
        WASHER_A_MINUTE_LATER,
        WASHER_ALMOST_DONE,
        address=WASHER_ADDRESS,
        rssi=-81,
    )
    result = await _async_time_out(hass, flow_id, check)

    _assert_menu(result, "verify_failed", shown)
    result = await _async_add(hass, flow_id)
    _assert_entry(
        result,
        title="Samsung Washer",
        device_type=0x20,
        serial_tail=None,
        address=WASHER_ADDRESS,
        source=SOURCE_USER,
    )


async def test_user_step_last_frame_is_identity(hass: HomeAssistant) -> None:
    """Test an appliance whose status frame was replaced in the history."""
    await _async_inject(hass, FRIDGE_IDLE)
    await _async_inject(hass, FRIDGE_420C_WITH_SCAN_RSP)
    last = bluetooth.async_last_service_info(hass, FRIDGE_ADDRESS, connectable=False)
    assert last is not None
    assert last.manufacturer_data == {SAMSUNG_COMPANY_ID: FRIDGE_420C_WITH_SCAN_RSP}

    result = await _async_start_user_flow(hass)

    # Without a listening window only the identity frame is known.
    assert result["type"] is FlowResultType.FORM
    assert _choices(result) == {FRIDGE_ADDRESS: _label("Samsung Appliance (231A)")}


async def test_user_step_lists_appliance_with_other_identity(
    hass: HomeAssistant,
) -> None:
    """Test a status frame qualifying a device whose identity frame did not."""
    await _async_inject(hass, OTHER_420C + SCAN_RSP)
    result = await _async_start_user_flow(hass)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_devices_found"

    with _flow_delay("USER_SCAN_WINDOW", USER_SCAN_WINDOW), _spy_on_scan() as spy:
        task = hass.async_create_task(_async_start_user_flow(hass))
        await _async_wait_for(spy.listening)
        inject_service_info(hass, make_service_info(FRIDGE_IDLE))
        _async_elapse(hass, USER_SCAN_WINDOW)
        result = await task

    assert result["type"] is FlowResultType.FORM
    assert _choices(result) == {FRIDGE_ADDRESS: FRIDGE_LABEL}


async def test_user_step_listens_for_status_frame(hass: HomeAssistant) -> None:
    """Test the listening window naming an appliance last seen by identity."""
    await _async_inject(hass, FRIDGE_IDLE)
    await _async_inject(hass, FRIDGE_420C_WITH_SCAN_RSP)

    with _flow_delay("USER_SCAN_WINDOW", USER_SCAN_WINDOW), _spy_on_scan() as spy:
        task = hass.async_create_task(_async_start_user_flow(hass))
        await _async_wait_for(spy.listening)
        assert not task.done()
        spy.cancels[0].assert_not_called()

        inject_service_info(hass, make_service_info(FRIDGE_DOOR_OPEN, rssi=-48))
        await asyncio.sleep(0)
        assert not task.done()

        _async_elapse(hass, USER_SCAN_WINDOW)
        result = await task

    assert len(spy.cancels) == 1
    spy.cancels[0].assert_called_once_with()
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    # The signal strength is that of the advertisement heard last.
    assert _choices(result) == {
        FRIDGE_ADDRESS: _label("Samsung Refrigerator (231A)", rssi=-48)
    }

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input={CONF_ADDRESS: FRIDGE_ADDRESS}
    )
    _assert_menu(
        result,
        "bluetooth_confirm",
        _placeholders("Samsung Refrigerator (231A)", rssi="-48"),
    )
    result = await _async_add(hass, result["flow_id"])

    _assert_entry(
        result,
        title="Samsung Refrigerator (231A)",
        device_type=0x00,
        serial_tail="231A",
        source=SOURCE_USER,
    )


async def test_user_step_listens_after_bare_scan_response(hass: HomeAssistant) -> None:
    """Test the listening window finding an appliance hidden by a scan response."""
    await _async_inject(hass, SCAN_RSP)

    with _flow_delay("USER_SCAN_WINDOW", USER_SCAN_WINDOW), _spy_on_scan() as spy:
        task = hass.async_create_task(_async_start_user_flow(hass))
        await _async_wait_for(spy.listening)
        inject_service_info(hass, make_service_info(FRIDGE_IDLE))
        _async_elapse(hass, USER_SCAN_WINDOW)
        result = await task

    assert result["type"] is FlowResultType.FORM
    # The serial number tail of the scan response and the type of the status
    # frame are merged.
    assert _choices(result) == {FRIDGE_ADDRESS: FRIDGE_LABEL}


async def test_user_step_lists_appliances_first_heard_while_listening(
    hass: HomeAssistant,
) -> None:
    """Test the listening window finding appliances that were not seen before."""
    _mock_entry(OVEN_ADDRESS).add_to_hass(hass)

    with _flow_delay("USER_SCAN_WINDOW", USER_SCAN_WINDOW), _spy_on_scan() as spy:
        task = hass.async_create_task(_async_start_user_flow(hass))
        await _async_wait_for(spy.listening)
        await _async_deliver(hass, WASHER_RUNNING, address=WASHER_ADDRESS, rssi=-77)
        await _async_deliver(hass, SAMSUNG_TV_4204, address=TV_ADDRESS, rssi=-30)
        await _async_deliver(hass, OVEN_COOKING, address=OVEN_ADDRESS, rssi=-35)
        await _async_deliver(hass, FRIDGE_420C, rssi=-58)
        await _async_deliver(hass, FRIDGE_IDLE_WITH_SCAN_RSP, rssi=-52)
        await _async_deliver(
            hass,
            FRIDGE_IDLE,
            address=UNRELATED_ADDRESS,
            company_id=UNRELATED_COMPANY_ID,
        )
        await _async_deliver(hass, None, address=SILENT_ADDRESS)
        assert not task.done()
        _async_elapse(hass, USER_SCAN_WINDOW)
        result = await task

    assert result["type"] is FlowResultType.FORM
    assert list(_choices(result).items()) == [
        (FRIDGE_ADDRESS, _label("Samsung Refrigerator (231A)", rssi=-52)),
        (WASHER_ADDRESS, _label("Samsung Washer", WASHER_ADDRESS, -77)),
    ]

    # The flow stopped listening: what is heard later is not offered.
    await _async_inject(hass, WASHER_RUNNING, address=BUDS_ADDRESS)
    with pytest.raises(InvalidData):
        await hass.config_entries.flow.async_configure(
            result["flow_id"], user_input={CONF_ADDRESS: BUDS_ADDRESS}
        )
    spy.cancels[0].assert_called_once_with()


async def test_user_step_already_configured(hass: HomeAssistant) -> None:
    """Test picking an appliance that was set up while the picker was open."""
    await _async_inject(hass, FRIDGE_IDLE_WITH_SCAN_RSP)
    result = await _async_start_user_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert _choices(result) == {FRIDGE_ADDRESS: FRIDGE_LABEL}

    entry = _mock_entry(FRIDGE_ADDRESS)
    entry.add_to_hass(hass)

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input={CONF_ADDRESS: FRIDGE_ADDRESS}
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert hass.config_entries.async_entries(DOMAIN) == [entry]


async def test_user_step_replaces_discovery_in_progress(hass: HomeAssistant) -> None:
    """Test setting up by hand an appliance whose discovery awaits the user."""
    await _async_inject(hass, FRIDGE_IDLE_WITH_SCAN_RSP)
    discovery_flows = _flows(hass)
    assert len(discovery_flows) == 1
    assert discovery_flows[0]["step_id"] == "bluetooth_confirm"

    result = await _async_start_user_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert _choices(result) == {FRIDGE_ADDRESS: FRIDGE_LABEL}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input={CONF_ADDRESS: FRIDGE_ADDRESS}
    )

    # Both flows are at their menu until one of them adds the appliance.
    assert result["type"] is FlowResultType.MENU
    assert len(_flows(hass)) == 2

    result = await _async_add(hass, result["flow_id"])

    _assert_entry(
        result,
        title="Samsung Refrigerator (231A)",
        device_type=0x00,
        serial_tail="231A",
        source=SOURCE_USER,
    )
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1
    # The discovery is of no use any more.
    assert _flows(hass) == []


async def test_user_step_sets_up_ignored_appliance(hass: HomeAssistant) -> None:
    """Test setting up by hand an appliance whose discovery was ignored."""
    _mock_entry(FRIDGE_ADDRESS, source=SOURCE_IGNORE).add_to_hass(hass)
    await _async_inject(hass, FRIDGE_IDLE_WITH_SCAN_RSP)
    assert _flows(hass) == []

    result = await _async_start_user_flow(hass)

    assert result["type"] is FlowResultType.FORM
    assert _choices(result) == {FRIDGE_ADDRESS: FRIDGE_LABEL}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input={CONF_ADDRESS: FRIDGE_ADDRESS}
    )
    assert result["type"] is FlowResultType.MENU
    result = await _async_add(hass, result["flow_id"])

    entry = _assert_entry(
        result,
        title="Samsung Refrigerator (231A)",
        device_type=0x00,
        serial_tail="231A",
        source=SOURCE_USER,
    )
    assert hass.config_entries.async_entries(DOMAIN) == [entry]


async def test_user_step_listens_for_status_frame_of_chosen_appliance(
    hass: HomeAssistant,
) -> None:
    """Test picking an appliance of which the picker only knew the identity."""
    await _async_inject(hass, FRIDGE_420C_WITH_SCAN_RSP)
    result = await _async_start_user_flow(hass)
    flow_id = result["flow_id"]
    assert _choices(result) == {FRIDGE_ADDRESS: _label("Samsung Appliance (231A)")}

    with (
        _flow_delay("ADVERTISEMENT_WAIT_TIMEOUT", ADVERTISEMENT_WAIT_TIMEOUT),
        _flow_delay("REOPEN_WAIT_TIMEOUT", REOPEN_WAIT_TIMEOUT),
        _spy_on_listening() as spy,
    ):
        chosen = hass.async_create_task(
            hass.config_entries.flow.async_configure(
                flow_id, user_input={CONF_ADDRESS: FRIDGE_ADDRESS}
            )
        )
        await _async_wait_for(spy.listening)
        # Longer than a reopened dialog waits: nothing has been shown yet.
        _async_elapse(hass, REOPEN_WAIT_TIMEOUT)
        await _async_deliver(hass, FRIDGE_420C)
        assert not chosen.done()
        await _async_deliver(hass, FRIDGE_IDLE)
        result = await chosen

    # The picker listened for a moment only, and a scanner can go much longer
    # without reporting a status frame: the wait is that of a discovery.
    assert spy.timeouts == [ADVERTISEMENT_WAIT_TIMEOUT]
    _assert_menu(
        result, "bluetooth_confirm", _placeholders("Samsung Refrigerator (231A)")
    )
    result = await _async_add(hass, flow_id)
    _assert_entry(
        result,
        title="Samsung Refrigerator (231A)",
        device_type=0x00,
        serial_tail="231A",
        source=SOURCE_USER,
    )


async def test_user_step_gives_up_on_status_frame_of_chosen_appliance(
    hass: HomeAssistant,
) -> None:
    """Test picking an appliance of which only identity frames are heard."""
    await _async_inject(hass, FRIDGE_420C_WITH_SCAN_RSP)
    result = await _async_start_user_flow(hass)
    flow_id = result["flow_id"]

    with (
        _flow_delay("ADVERTISEMENT_WAIT_TIMEOUT", ADVERTISEMENT_WAIT_TIMEOUT),
        _flow_delay("REOPEN_WAIT_TIMEOUT", REOPEN_WAIT_TIMEOUT),
        _spy_on_listening() as spy,
    ):
        chosen = hass.async_create_task(
            hass.config_entries.flow.async_configure(
                flow_id, user_input={CONF_ADDRESS: FRIDGE_ADDRESS}
            )
        )
        await _async_wait_for(spy.listening)
        await _async_deliver(hass, FRIDGE_420C, SCAN_RSP)
        _async_elapse(hass, REOPEN_WAIT_TIMEOUT)
        await _async_yield()
        assert not chosen.done()
        assert spy.timeouts == [ADVERTISEMENT_WAIT_TIMEOUT]
        _async_elapse(hass, ADVERTISEMENT_WAIT_TIMEOUT)
        result = await chosen

        # Showing the form again only waits briefly: somebody is looking at it.
        spy.listening.clear()
        refreshed = hass.async_create_task(_async_show(hass, flow_id))
        await _async_wait_for(spy.listening)
        assert spy.timeouts == [ADVERTISEMENT_WAIT_TIMEOUT, REOPEN_WAIT_TIMEOUT]
        _async_elapse(hass, REOPEN_WAIT_TIMEOUT)
        assert await refreshed == result

    assert spy.timeouts == [ADVERTISEMENT_WAIT_TIMEOUT, REOPEN_WAIT_TIMEOUT]
    _assert_confirm_form(result, _placeholders("Samsung Appliance (231A)"))
    result = await _async_confirm(hass, flow_id)
    _assert_entry(
        result,
        title="Samsung Appliance (231A)",
        device_type=None,
        serial_tail="231A",
        source=SOURCE_USER,
    )


async def test_user_step_of_appliance_added_while_waiting(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Test the chosen appliance being added by its discovery meanwhile."""
    await _async_inject(hass, FRIDGE_420C_WITH_SCAN_RSP)
    discovery_id = _flows(hass)[0]["flow_id"]
    result = await _async_start_user_flow(hass)

    with (
        _flow_delay("ADVERTISEMENT_WAIT_TIMEOUT", ADVERTISEMENT_WAIT_TIMEOUT),
        _spy_on_listening() as spy,
    ):
        chosen = hass.async_create_task(
            hass.config_entries.flow.async_configure(
                result["flow_id"], user_input={CONF_ADDRESS: FRIDGE_ADDRESS}
            )
        )
        await _async_wait_for(spy.listening)

        result = await _async_confirm(hass, discovery_id)
        entry = _assert_entry(
            result,
            title="Samsung Appliance (231A)",
            device_type=None,
            serial_tail="231A",
        )

        # Home Assistant ended the other flow with that. Its wait is over at
        # once, and it says why there is nothing left to set up.
        async with asyncio.timeout(5):
            result = await chosen

    assert spy.timeouts == [ADVERTISEMENT_WAIT_TIMEOUT]
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert _flows(hass) == []
    assert hass.config_entries.async_entries(DOMAIN) == [entry]
    assert _errors(caplog) == []


@pytest.mark.parametrize(
    ("age", "compared"),
    [
        pytest.param(0.3, True, id="a_moment_ago"),
        pytest.param(BASELINE_MAX_AGE, True, id="just_recent_enough"),
        pytest.param(BASELINE_MAX_AGE + 0.001, False, id="just_too_long_ago"),
        pytest.param(600, False, id="ten_minutes_ago"),
    ],
)
async def test_user_step_takes_in_frame_heard_since_picker_scanned(
    hass: HomeAssistant, flow_clock: _FlowClock, age: float, compared: bool
) -> None:
    """Test the advertisement a flow is handed when it begins to follow."""
    _mock_entry(FRIDGE_ADDRESS, source=SOURCE_IGNORE).add_to_hass(hass)
    await _async_inject(hass, FRIDGE_420C, monotonic_time=flow_clock.ago(age + 60))
    result = await _async_start_user_flow(hass)
    flow_id = result["flow_id"]
    assert _choices(result) == {FRIDGE_ADDRESS: _label("Samsung Appliance")}
    # The picker is open and no longer listens. The appliance is heard once
    # more, with its door closed, and then falls silent.
    await _async_inject(
        hass, FRIDGE_IDLE_WITH_SCAN_RSP, monotonic_time=flow_clock.ago(age)
    )

    with (
        _flow_delay("ADVERTISEMENT_WAIT_TIMEOUT", ADVERTISEMENT_WAIT_TIMEOUT),
        _spy_on_listening() as spy,
    ):
        result = await hass.config_entries.flow.async_configure(
            flow_id, user_input={CONF_ADDRESS: FRIDGE_ADDRESS}
        )

    # However old that advertisement is, it tells what the appliance is: the
    # flow does not wait for another one, and it offers the check.
    assert spy.timeouts == []
    _assert_menu(
        result,
        "bluetooth_confirm",
        _placeholders("Samsung Refrigerator (231A)", age=str(int(age))),
    )
    await _async_start_check(hass, flow_id)
    check = _check_task(hass, flow_id)

    # The state it shows is another matter: it only counts while it is recent.
    await _async_deliver(hass, FRIDGE_DOOR_OPEN, monotonic_time=flow_clock.now)
    assert check.done() is compared
    await _async_deliver(hass, FRIDGE_IDLE, monotonic_time=flow_clock.now)

    result = await _async_finish_check(hass, flow_id, check)
    _assert_entry(
        result,
        title="Samsung Refrigerator (231A)",
        device_type=0x00,
        serial_tail="231A",
        source=SOURCE_USER,
    )


# --- The timing of a real Bluetooth proxy --------------------------------------

# An ESPHome proxy drops advertisements it has reported before. The appliance
# alternates two frames, so its status frames reach Home Assistant in short
# bursts, with nothing but identity frames for up to a quarter of a minute in
# between. The capture holds 144 seconds of that, during which Power Cool,
# Power Freeze and the fridge setpoint were switched and switched back.
PROXY_CAPTURE = load_fixture("esphome_proxy.json")
PROXY_REPORTS: list[dict[str, Any]] = [
    event for event in PROXY_CAPTURE["events"] if "raw" in event
]
PROXY_TAPS: list[float] = [
    event["t"] for event in PROXY_CAPTURE["events"] if "action" in event
]


def _proxy_payload(event: dict[str, Any]) -> bytes:
    """Return the manufacturer payload Home Assistant reads from a proxy report."""
    manufacturer_data = parse_advertisement_data_bytes(bytes.fromhex(event["raw"]))[3]
    return manufacturer_data[SAMSUNG_COMPANY_ID]


# When each status frame was reported, and the frame.
PROXY_STATUS: list[tuple[float, bytes]] = [
    (event["t"], payload)
    for event in PROXY_REPORTS
    if (payload := _proxy_payload(event)).startswith(b"\x42\x1f")
]
# The first report that Home Assistant starts a discovery for: an identity
# frame that is not hidden behind its scan response.
PROXY_DISCOVERY = next(
    index
    for index, event in enumerate(PROXY_REPORTS)
    if _proxy_payload(event).startswith(b"\x42")
)
# Every whole second at which the check can be started with a change still to
# come: from the first status frame to the last tap.
PROXY_CHECK_STARTS = range(math.ceil(PROXY_STATUS[0][0]), math.ceil(PROXY_TAPS[-1]))
# Every whole second at which the picker can be opened with enough of the
# capture left for its scan and the wait that may follow.
PROXY_PICKER_STARTS = range(
    math.floor(PROXY_REPORTS[-1]["t"] - USER_SCAN_WINDOW - ADVERTISEMENT_WAIT_TIMEOUT)
)
PROXY_DELIVERIES = [
    pytest.param(True, id="with_raw_data"),
    pytest.param(False, id="parsed_fields_only"),
]


def _proxy_report(
    event: dict[str, Any], *, with_raw: bool, received: float
) -> BluetoothServiceInfoBleak:
    """Build what Home Assistant gets for one report of the proxy."""
    return make_service_info(
        _proxy_payload(event),
        rssi=event["rssi"],
        raw=bytes.fromhex(event["raw"]) if with_raw else None,
        monotonic_time=received,
    )


def _proxy_state_changes_after(start: float) -> float:
    """Return when the proxy first reports a state unlike the one before a time."""
    known = [payload for reported, payload in PROXY_STATUS if reported < start][-1]
    return next(
        reported
        for reported, payload in PROXY_STATUS
        if reported >= start and payload != known
    )


def test_proxy_capture_holds_the_gaps_the_flow_has_to_cope_with() -> None:
    """Test the capture being what the tests below take it for."""
    assert PROXY_CAPTURE["fridge_address"] == FRIDGE_ADDRESS
    assert len(PROXY_REPORTS) == 183
    assert len(PROXY_TAPS) == 6
    assert PROXY_DISCOVERY == 1
    status_times = [reported for reported, _ in PROXY_STATUS]
    gaps = [later - earlier for earlier, later in pairwise(status_times)]
    # Longer than a reopened dialog waits, shorter than a discovery waits and
    # than the state from before a check may be old.
    assert REOPEN_WAIT_TIMEOUT < 14 < max(gaps) < BASELINE_MAX_AGE
    assert max(gaps) < ADVERTISEMENT_WAIT_TIMEOUT
    assert PROXY_STATUS[0][0] < ADVERTISEMENT_WAIT_TIMEOUT
    # Each tap changed the state once, before the next tap.
    changes = [
        reported
        for (_, known), (reported, payload) in pairwise(PROXY_STATUS)
        if payload != known
    ]
    assert len(changes) == len(PROXY_TAPS)
    assert all(
        tap < changed < following
        for tap, changed, following in zip(
            PROXY_TAPS, changes, [*PROXY_TAPS[1:], math.inf], strict=True
        )
    )
    assert list(PROXY_CHECK_STARTS) == list(range(9, 122))
    assert list(PROXY_PICKER_STARTS) == list(range(121))


@pytest.mark.parametrize("with_raw", PROXY_DELIVERIES)
@pytest.mark.parametrize("start", PROXY_CHECK_STARTS)
async def test_owner_passes_check_started_at_any_time_through_proxy(
    hass: HomeAssistant, flow_clock: _FlowClock, start: int, with_raw: bool
) -> None:
    """Test a check on the timing of a real proxy, whenever it is started."""
    # The refrigerator is discovered at the beginning of the capture. The user
    # starts the check at the given second and operates the appliance at the
    # next tap of the capture, or did so a few seconds before.
    began = flow_clock.now

    def _report(event: dict[str, Any]) -> None:
        flow_clock.now = began + event["t"]
        inject_service_info(
            hass, _proxy_report(event, with_raw=with_raw, received=flow_clock.now)
        )

    earlier = [event for event in PROXY_REPORTS if event["t"] < start]
    with (
        _flow_delay("ADVERTISEMENT_WAIT_TIMEOUT", ADVERTISEMENT_WAIT_TIMEOUT),
        _spy_on_listening() as spy,
    ):
        for event in earlier[: PROXY_DISCOVERY + 1]:
            _report(event)
        await _async_wait_for(spy.listening)
        for event in earlier[PROXY_DISCOVERY + 1 :]:
            _report(event)
            await _async_yield()
        await _async_settle(hass)
    flow_id = _flows(hass)[0]["flow_id"]

    flow_clock.now = began + start
    result = await _async_start_check(hass, flow_id)
    _assert_progress(
        result,
        "verify_refrigerator",
        _placeholders(
            "Samsung Refrigerator (231A)",
            rssi=str(earlier[-1]["rssi"]),
            age=str(int(start - earlier[-1]["t"])),
        ),
    )
    check = _check_task(hass, flow_id)
    ended_at: float | None = None
    for event in PROXY_REPORTS[len(earlier) :]:
        # The check runs out of time when the capture has got that far.
        _async_elapse(hass, event["t"] - start)
        _report(event)
        await _async_yield()
        if check.done():
            ended_at = event["t"]
            break

    # The first status frame that shows another state than the one the flow
    # knew when the check began passes it, even when that is the first status
    # frame the proxy reports during the check.
    assert ended_at == _proxy_state_changes_after(start)
    assert ended_at - start < VERIFY_TIMEOUT
    result = await _async_finish_check(hass, flow_id, check)
    _assert_entry(
        result,
        title="Samsung Refrigerator (231A)",
        device_type=0x00,
        serial_tail="231A",
    )


@pytest.mark.parametrize("opened", PROXY_PICKER_STARTS)
async def test_picker_offers_check_opened_at_any_time_through_proxy(
    hass: HomeAssistant, flow_clock: _FlowClock, opened: int
) -> None:
    """Test manual setup on the timing of a real proxy, whenever it is begun."""
    # The user opens the picker at the given second and chooses the
    # refrigerator as soon as it is listed. Its discovery was ignored, so that
    # no other flow is involved. The reports are delivered as a proxy delivers
    # them, with the raw advertising data.
    _mock_entry(FRIDGE_ADDRESS, source=SOURCE_IGNORE).add_to_hass(hass)
    began = flow_clock.now
    listed = opened + USER_SCAN_WINDOW

    def _report(event: dict[str, Any]) -> None:
        flow_clock.now = began + event["t"]
        inject_service_info(
            hass, _proxy_report(event, with_raw=True, received=flow_clock.now)
        )

    earlier = [event for event in PROXY_REPORTS if event["t"] < opened]
    scanned = [event for event in PROXY_REPORTS if opened <= event["t"] < listed]
    later = [
        event
        for event in PROXY_REPORTS
        if listed <= event["t"] < listed + ADVERTISEMENT_WAIT_TIMEOUT
    ]
    for event in earlier:
        _report(event)
    await _async_settle(hass)

    with (
        _flow_delay("USER_SCAN_WINDOW", USER_SCAN_WINDOW),
        _flow_delay("ADVERTISEMENT_WAIT_TIMEOUT", ADVERTISEMENT_WAIT_TIMEOUT),
        _flow_delay("REOPEN_WAIT_TIMEOUT", REOPEN_WAIT_TIMEOUT),
        _spy_on_scan() as scan,
        _spy_on_listening() as spy,
    ):
        flow_clock.now = began + opened
        picker = hass.async_create_task(_async_start_user_flow(hass))
        await _async_wait_for(scan.listening)
        for event in scanned:
            _report(event)
            await _async_yield()
        flow_clock.now = began + listed
        _async_elapse(hass, USER_SCAN_WINDOW)
        result = await picker
        assert list(_choices(result)) == [FRIDGE_ADDRESS]

        chosen = hass.async_create_task(
            hass.config_entries.flow.async_configure(
                result["flow_id"], user_input={CONF_ADDRESS: FRIDGE_ADDRESS}
            )
        )
        await _async_yield()
        for event in later:
            # A wait of the flow runs out when the capture has got that far.
            _async_elapse(hass, event["t"] - listed)
            await _async_yield()
            if chosen.done():
                break
            _report(event)
            await _async_yield()
        # Whatever the flow still waits for at this point was not heard in time.
        _async_elapse(hass, ADVERTISEMENT_WAIT_TIMEOUT)
        result = await chosen

    # A status frame is reported in time at every second of the capture, so
    # the appliance is named and can be checked.
    assert result["type"] is FlowResultType.MENU
    assert result["step_id"] == "bluetooth_confirm"
    shown = result["description_placeholders"]
    assert shown is not None
    assert shown["name"].startswith("Samsung Refrigerator")
    # The dialog only waited when neither the picker nor Home Assistant had a
    # status frame, and then for as long as a discovery waits.
    assert spy.timeouts[:1] in ([], [ADVERTISEMENT_WAIT_TIMEOUT])


# --- Texts ---------------------------------------------------------------------


def _flow_texts(path: Path) -> dict[str, Any]:
    """Return the config flow section of a translation file."""
    return json.loads(path.read_text(encoding="utf-8"))["config"]


def _texts(node: Any) -> list[str]:
    """Return every text at or below a node of a translation file."""
    if isinstance(node, str):
        return [node]
    return [text for child in node.values() for text in _texts(child)]


def _placeholders_in(node: Any) -> set[str]:
    """Return the names of the placeholders used at or below a node."""
    return {name for text in _texts(node) for name in re.findall(r"\{(\w+)\}", text)}


@pytest.mark.parametrize("path", STRING_FILES)
@pytest.mark.parametrize(
    ("section", "key"),
    [
        ("abort", "already_configured"),
        ("abort", "already_in_progress"),
        ("abort", "no_devices_found"),
        ("abort", "not_supported"),
        ("step", "user"),
        ("step", "bluetooth_confirm"),
        ("step", "verify_failed"),
        ("progress", "verify_refrigerator"),
        ("progress", "verify_refrigerator_settings"),
        ("progress", "verify_laundry"),
        ("progress", "verify_cooking"),
        ("progress", "verify_microwave"),
        ("progress", "verify_air"),
        ("progress", "verify_vacuum"),
    ],
)
def test_flow_strings_are_translated(path: Path, section: str, key: str) -> None:
    """Test every step, instruction and abort reason of the flow having a text."""
    config = _flow_texts(path)

    assert config["flow_title"] == "{name}"
    assert config[section][key]
    assert all(_texts(config[section][key]))
    assert config["step"]["user"]["data"][CONF_ADDRESS]


@pytest.mark.parametrize("path", STRING_FILES)
def test_flow_strings_have_nothing_unused(path: Path) -> None:
    """Test the texts being those of the steps and instructions of the flow."""
    config = _flow_texts(path)

    assert set(config) == {"flow_title", "step", "progress", "abort"}
    # The check itself is a progress step, which takes its text from "progress";
    # adding and the passed check lead straight to the config entry.
    assert set(config["step"]) == {"user", "bluetooth_confirm", "verify_failed"}
    assert set(config["progress"]) == {
        *VERIFY_ACTIONS.values(),
        VERIFY_REFRIGERATOR_SETTINGS,
    }
    assert set(config["abort"]) == {
        "already_configured",
        "already_in_progress",
        "no_devices_found",
        "not_supported",
    }


@pytest.mark.parametrize("path", STRING_FILES)
@pytest.mark.parametrize("step_id", ["bluetooth_confirm", "verify_failed"])
def test_menu_options_are_translated(path: Path, step_id: str) -> None:
    """Test both menus naming exactly the options the flow offers."""
    step = _flow_texts(path)["step"][step_id]

    assert step["description"]
    assert list(step["menu_options"]) == MENU_OPTIONS
    assert all(step["menu_options"].values())
    assert set(step.get("menu_option_descriptions", {})) <= set(MENU_OPTIONS)
    assert all(step.get("menu_option_descriptions", {}).values())


@pytest.mark.parametrize("path", STRING_FILES)
def test_string_placeholders_are_provided_by_flow(path: Path) -> None:
    """Test no text referring to something the flow does not fill in."""
    config = _flow_texts(path)

    # The picker, the menu options and the abort reasons get no placeholders.
    assert _placeholders_in(config["step"]["user"]) == set()
    assert _placeholders_in(config["abort"]) == set()
    assert _placeholders_in(config["step"]["bluetooth_confirm"]) <= PLACEHOLDERS
    assert _placeholders_in(config["step"]["verify_failed"]) <= PLACEHOLDERS
    assert _placeholders_in(config["progress"]) <= PLACEHOLDERS


@pytest.mark.parametrize("path", STRING_FILES)
def test_strings_tell_user_what_flow_knows(path: Path) -> None:
    """Test the texts showing what helps to tell appliances apart."""
    config = _flow_texts(path)
    confirm = config["step"]["bluetooth_confirm"]

    assert _placeholders_in(confirm["description"]) == {
        "name",
        "rssi",
        "scanner",
        "age",
        "address",
    }
    # The signal line also says how old that reading is. The age is a bare
    # number of seconds, so no word depends on its value. The scanner has a
    # line of its own, because its name and address can be long.
    lines = confirm["description"].splitlines()
    assert "Signal strength: {rssi} dBm ({age} s ago)" in lines
    assert "Received by: {scanner}" in lines
    # A step without a title of its own is shown under the name of the flow.
    assert _placeholders_in(confirm.get("title", "")) <= {"name"}
    assert _placeholders_in(config["step"]["verify_failed"]["description"]) == {
        "name",
        "seconds",
    }
    assert [_placeholders_in(text) for text in config["progress"].values()] == [
        {"name", "seconds"}
    ] * len(config["progress"])


async def test_flow_provides_placeholders_of_its_texts(hass: HomeAssistant) -> None:
    """Test every step that shows a text filling in the same placeholders."""
    form = await _async_start_discovery(hass, HOOD_STATUS, address=OVEN_ADDRESS)
    menu = await _async_start_discovery(hass, FRIDGE_IDLE)
    flow_id = menu["flow_id"]
    progress = await _async_start_check(hass, flow_id)
    failed = await _async_time_out(hass, flow_id, _check_task(hass, flow_id))

    assert form["type"] is FlowResultType.FORM
    assert menu["type"] is FlowResultType.MENU
    assert progress["type"] is FlowResultType.SHOW_PROGRESS
    assert failed["type"] is FlowResultType.MENU
    assert [
        set(result["description_placeholders"] or {})
        for result in (form, menu, progress, failed)
    ] == [PLACEHOLDERS] * 4
    assert (
        progress["progress_action"]
        in _flow_texts(INTEGRATION / "strings.json")["progress"]
    )
    assert _flows(hass)[0]["context"]["title_placeholders"].keys() == {"name"}


@pytest.mark.parametrize("path", STRING_FILES)
@pytest.mark.parametrize(
    ("keys", "says", "does_not_say"),
    [
        pytest.param(
            ("progress", "verify_refrigerator"),
            "leave it open until this step finishes",
            "a few seconds",
            id="door_stays_open_until_step_finishes",
        ),
        pytest.param(
            ("progress", "verify_refrigerator_settings"),
            "Change a temperature setting",
            "door",
            id="no_door_to_open",
        ),
        pytest.param(
            ("progress", "verify_laundry"),
            "Start a cycle on your appliance now",
            "Turn your appliance on or off now",
            id="laundry_does_not_lead_with_power",
        ),
        pytest.param(
            ("progress", "verify_cooking"),
            "If your appliance is cooking, stop it",
            "Start or stop cooking",
            id="cooking_appliance_is_stopped_first",
        ),
        pytest.param(
            ("progress", "verify_microwave"),
            "Never run it empty",
            "Start or stop cooking",
            id="microwave_is_not_run_empty",
        ),
        pytest.param(
            ("step", "verify_failed", "description"),
            "may not be yours, the change may not have been received",
            "probably not yours",
            id="failure_names_every_cause",
        ),
        pytest.param(
            ("step", "bluetooth_confirm", "menu_options", "verify"),
            "Check that it is yours first",
            "mine",
            id="second_person",
        ),
        pytest.param(
            ("step", "bluetooth_confirm", "menu_option_descriptions", "verify"),
            "while Home Assistant watches",
            "and watch",
            id="home_assistant_watches",
        ),
        pytest.param(
            ("step", "bluetooth_confirm", "description"),
            "four characters in parentheses",
            "brackets",
            id="parentheses",
        ),
    ],
)
def test_flow_strings_say_what_user_can_do(
    path: Path, keys: tuple[str, ...], says: str, does_not_say: str
) -> None:
    """Test the wording that keeps an owner from failing or harming anything."""
    text = reduce(getitem, keys, _flow_texts(path))

    assert says in text
    assert does_not_say not in text


@pytest.mark.parametrize("path", STRING_FILES)
def test_flow_strings_follow_home_assistant_style(path: Path) -> None:
    """Test the texts addressing the user directly, in plain text."""
    texts = _texts(_flow_texts(path))

    # No first person, no "please" and no markup.
    assert [
        text
        for text in texts
        if re.search(r"\b(I|me|my|mine|please)\b|<\w|</", text, re.IGNORECASE)
    ] == []


def _readme_section(heading: str) -> str:
    """Return one section of the README, without the sections below it."""
    section = README.read_text(encoding="utf-8").split(f"\n{heading}\n", 1)[1]
    return re.split(r"\n#{1,6} ", section, maxsplit=1)[0]


@pytest.mark.parametrize("option", MENU_OPTIONS)
def test_readme_names_menu_options_as_flow_does(option: str) -> None:
    """Test the README quoting the choices of the confirmation as they read."""
    step = _flow_texts(INTEGRATION / "strings.json")["step"]["bluetooth_confirm"]

    assert f"**{step['menu_options'][option]}" in _readme_section("### Is it yours?")


def test_readme_says_what_check_does_not_prove() -> None:
    """Test the README not promising more than the check can tell."""
    section = " ".join(_readme_section("### Is it yours?").split())

    assert "not who" in section
    assert "in parentheses" in section
    assert f"up to {VERIFY_TIMEOUT} seconds" in section
    # A change since the appliance was heard shortly before the check counts.
    assert f"in the {BASELINE_MAX_AGE} seconds before them" in section


def test_readme_says_reading_has_an_age() -> None:
    """Test the README telling that the reception shown can be an old one."""
    section = " ".join(_readme_section("### Is it yours?").split())

    assert "how many seconds ago" in section
    assert "a reading that is minutes old" in section
