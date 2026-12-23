"""Config flow for Samsung Appliances BLE.

Samsung appliances broadcast to everyone within Bluetooth range, so in an
apartment building Home Assistant also hears the neighbors' appliances. The
flow therefore shows how strongly, by which scanner and how long ago an
appliance was heard, and offers a check: the user operates the appliance while
Home Assistant watches its broadcast for the change. A change shows that
somebody operated the appliance during the check or just before it, not who
did.

From the moment a flow has found its appliance until it ends, it follows the
advertisements of that appliance with one passive listener. What the flow
knows about the appliance is then seconds old whenever the user opens it,
even when a scanner that drops repeated advertisements reports the status
frames in bursts.
"""

import asyncio
from collections.abc import Callable
from contextlib import suppress
from typing import Any, override

import probatio

from homeassistant.components import bluetooth
from homeassistant.components.bluetooth import (
    BluetoothCallbackMatcher,
    BluetoothChange,
    BluetoothScanningMode,
    BluetoothServiceInfoBleak,
)
from homeassistant.config_entries import ConfigFlow, ConfigFlowContext, ConfigFlowResult
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import CALLBACK_TYPE, callback

from .const import (
    ADVERTISEMENT_WAIT_TIMEOUT,
    BASELINE_MAX_AGE,
    CONF_DEVICE_TYPE,
    CONF_SERIAL_TAIL,
    DOMAIN,
    REOPEN_WAIT_TIMEOUT,
    SERIAL_TAIL_GRACE,
    USER_SCAN_WINDOW,
    VERIFY_TIMEOUT,
    appliance_title,
)
from .protocol import (
    SAMSUNG_COMPANY_ID,
    ProductGroup,
    SamsungAppliance,
    is_supported_frame,
)

# The progress text that tells the user how to operate each kind of appliance.
# Appliances that are missing here broadcast nothing the user can change on
# demand, so they cannot be checked.
VERIFY_ACTIONS: dict[ProductGroup, str] = {
    ProductGroup.REFRIGERATOR: "verify_refrigerator",
    ProductGroup.LIVING: "verify_laundry",
    ProductGroup.COMPOSITE: "verify_laundry",
    ProductGroup.OVEN: "verify_cooking",
    ProductGroup.MICROWAVE: "verify_microwave",
    ProductGroup.COOKTOP: "verify_cooking",
    ProductGroup.AIR: "verify_air",
    ProductGroup.ROBOT_VACUUM: "verify_vacuum",
}
# The progress text for a refrigerator that has not reported a door: it is
# asked for a change of its settings, which every refrigerator frame carries.
VERIFY_REFRIGERATOR_SETTINGS = "verify_refrigerator_settings"

# Whether this Home Assistant release lets a flow mark itself as one that only
# asks for a confirmation. Home Assistant 2026.10 does. In 2026.12 the mark is
# gone from the flow context and the method that set it is deprecated.
MARKS_CONFIRM_ONLY = "confirm_only" in ConfigFlowContext.__optional_keys__

type OperatedState = tuple[Any, ...]
# Signal strength, name of the scanner and age of the reading in seconds, as
# the confirmation steps show them.
type Reception = tuple[str, str, str]
# What a flow waits for the advertisements of its appliance to tell, and the
# answer: whether they did.
type Waiter = tuple[Callable[[], bool], asyncio.Future[bool]]


def operated_state(appliance: SamsungAppliance) -> OperatedState | None:
    """Return the part of the state that changes when someone uses the appliance.

    Values that change continuously while a cycle runs (remaining time,
    progress) are left out. A state change is still not proof of ownership: a
    cycle that ends, or a neighbor using their own appliance inside the
    window, passes too; VERIFY_TIMEOUT keeps that window short.
    """
    if appliance.status is None:
        return None
    group = appliance.product_group
    if group is ProductGroup.REFRIGERATOR:
        return (
            appliance.door_open,
            appliance.power_cool,
            appliance.power_freeze,
            tuple(
                (zone, None if temp is None else (temp.value, temp.unit))
                for zone, temp in sorted(appliance.temperatures.items())
            ),
        )
    if group in (ProductGroup.LIVING, ProductGroup.COMPOSITE):
        return (
            appliance.operation_status,
            appliance.power_on,
            appliance.smart_control_enabled,
        )
    if group in (ProductGroup.OVEN, ProductGroup.MICROWAVE, ProductGroup.COOKTOP):
        return (appliance.cooking_state, appliance.smart_control_enabled)
    if group is ProductGroup.AIR:
        return (appliance.power_on,)
    if group is ProductGroup.ROBOT_VACUUM:
        return (appliance.vacuum_state, appliance.vacuum_charge_state)
    return None


class _Candidate:
    """An appliance seen while a flow is running."""

    def __init__(self) -> None:
        """Initialize the candidate."""
        self.appliance = SamsungAppliance()
        self.supported = False
        self.rssi: int | None = None
        self.source: str | None = None
        # When the last advertisement was received, on the monotonic clock.
        self.time: float | None = None
        # The status frames that became the state of the appliance: how many
        # there were, and when the last one was received.
        self.status_frames = 0
        self.status_time: float | None = None

    def update(self, service_info: BluetoothServiceInfoBleak) -> None:
        """Merge one advertisement.

        A device qualifies once it has sent a Device Quick Control frame, or an
        identity frame carrying the Samsung Digital Appliances manufacturer id.
        Identity frames of TVs, earbuds and tags never qualify.
        """
        frames = self.appliance.update_from_advertisement(
            service_info.manufacturer_data, service_info.raw
        )
        if any(is_supported_frame(frame) for frame in frames):
            self.supported = True
        # A status frame that was not merged, such as a truncated one, leaves
        # the state as it was: it says nothing about the appliance at the
        # time it was received.
        if any(frame is self.appliance.status for frame in frames):
            self.status_frames += 1
            self.status_time = service_info.time
        self.rssi = service_info.rssi
        self.source = service_info.source
        self.time = service_info.time

    @property
    def title(self) -> str:
        """Return the title for the config entry."""
        return appliance_title(
            self.appliance.device_type_id, self.appliance.serial_tail
        )

    @property
    def data(self) -> dict[str, Any]:
        """Return the config entry data."""
        return {
            CONF_DEVICE_TYPE: self.appliance.device_type_id,
            CONF_SERIAL_TAIL: self.appliance.serial_tail,
        }

    @property
    def verify_action(self) -> str | None:
        """Return the progress text for the ownership check, if one exists."""
        status = self.appliance.status
        if status is None:
            return None
        if status.product_group is ProductGroup.REFRIGERATOR:
            if not status.tlv_complete:
                # Only the header of a frame that could not be read. As long
                # as no frame of this refrigerator is understood, nothing the
                # user does would be seen: a check could never pass.
                return None
            if not self.appliance.has_door:
                return VERIFY_REFRIGERATOR_SETTINGS
        return VERIFY_ACTIONS.get(status.product_group)


class SamsungBleConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Samsung Appliances BLE."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize the config flow."""
        self._address: str | None = None
        self._candidate: _Candidate | None = None
        self._candidates: dict[str, _Candidate] = {}
        self._stop_following: CALLBACK_TYPE | None = None
        self._waiters: list[Waiter] = []
        self._verify_task: asyncio.Task[bool] | None = None
        self._verify_reception: Reception | None = None

    @callback
    def _async_follow(self, address: str, candidate: _Candidate) -> None:
        """Follow the appliance of this flow until the flow ends.

        Every advertisement of the appliance is merged into the candidate,
        beginning with the last one Home Assistant remembers. Whatever the
        flow waits for is decided on these advertisements, so none is missed
        between two waits, and the state of the appliance is as recent as its
        last status frame when the ownership check begins.
        """
        self._async_unfollow()
        self._address = address
        self._candidate = candidate

        @callback
        def _async_heard(
            service_info: BluetoothServiceInfoBleak, change: BluetoothChange
        ) -> None:
            candidate.update(service_info)
            for done, heard in self._waiters:
                if not heard.done() and done():
                    heard.set_result(True)

        self._stop_following = bluetooth.async_register_callback(
            self.hass,
            _async_heard,
            BluetoothCallbackMatcher(address=address, connectable=False),
            BluetoothScanningMode.PASSIVE,
        )

    @callback
    def _async_unfollow(self) -> None:
        """Stop following the appliance and end every wait for it."""
        if self._stop_following is not None:
            self._stop_following()
            self._stop_following = None
        for _, heard in self._waiters:
            # A wait that has just ended has its answer already.
            with suppress(asyncio.InvalidStateError):
                heard.set_result(False)

    async def _async_wait(self, done: Callable[[], bool], timeout: float) -> bool:
        """Wait for the advertisements of the appliance to make ``done`` true.

        ``done`` is asked now and after every advertisement that was merged.
        Returns False if they did not make it true within ``timeout`` seconds,
        or if the flow ended first.
        """
        if done():
            return True
        waiter: Waiter = (done, self.hass.loop.create_future())
        self._waiters.append(waiter)
        try:
            async with asyncio.timeout(timeout):
                return await waiter[1]
        except TimeoutError:
            return False
        finally:
            self._waiters.remove(waiter)

    async def _async_wait_for_details(self, timeout: float) -> None:
        """Wait until the appliance type and serial number tail are known.

        The first advertisement of a discovery is either an identity frame or
        a status frame; the title needs the other one too. The status frame is
        waited for up to ``timeout`` seconds. The serial tail only gets a short
        grace period, because passive scanners never receive the scan response
        it is sent in. Whatever is still missing afterwards is filled in by
        the coordinator when it shows up.
        """
        assert self._candidate is not None
        appliance = self._candidate.appliance
        if await self._async_wait(lambda: appliance.status is not None, timeout):
            await self._async_wait(
                lambda: appliance.serial_tail is not None, SERIAL_TAIL_GRACE
            )

    @override
    async def async_step_bluetooth(
        self, discovery_info: BluetoothServiceInfoBleak
    ) -> ConfigFlowResult:
        """Handle an appliance discovered through Bluetooth."""
        await self.async_set_unique_id(discovery_info.address)
        self._abort_if_unique_id_configured()
        candidate = _Candidate()
        candidate.update(discovery_info)
        if not candidate.supported and candidate.appliance.identity is None:
            return self.async_abort(reason="not_supported")
        self._async_follow(discovery_info.address, candidate)
        try:
            # An identity frame without the appliance manufacturer id is not
            # enough, but Home Assistant will not report this address again:
            # give it the chance to prove itself with a status frame first.
            await self._async_wait_for_details(ADVERTISEMENT_WAIT_TIMEOUT)
        except BaseException:
            # Not every Home Assistant release tells a flow that it is gone
            # when its first step does not return.
            self._async_unfollow()
            raise
        # Until its first step returns, this flow is not aborted when the
        # appliance is added from the picker, so look again after the wait.
        self._abort_if_unique_id_configured()
        if not candidate.supported:
            return self.async_abort(reason="not_supported")
        self.context["title_placeholders"] = {"name": candidate.title}
        return self._async_confirm()

    def _reception(self) -> Reception:
        """Return the last reading of the appliance: strength, scanner and age.

        When several scanners hear the appliance, the one Home Assistant
        currently uses for it is shown. A scanner that stopped hearing the
        appliance keeps its last reading for minutes, so the strongest stored
        reading is not necessarily a current one. Home Assistant can also go
        on using a scanner that lost the appliance, and remembers an appliance
        that fell silent, for many minutes: the age, in whole seconds, tells
        such a reading from a current one.
        """
        assert self._address is not None
        assert self._candidate is not None
        candidate = self._candidate
        rssi, scanner_name, received = candidate.rssi, candidate.source, candidate.time
        if info := bluetooth.async_last_service_info(
            self.hass, self._address, connectable=False
        ):
            rssi, scanner_name, received = info.rssi, info.source, info.time
            if scanner := bluetooth.async_scanner_by_source(self.hass, info.source):
                scanner_name = scanner.name
        age = "?"
        if received is not None:
            # Never negative, whatever clock a scanner stamped the reading with.
            age = str(max(0, int(bluetooth.MONOTONIC_TIME() - received)))
        return ("?" if rssi is None else str(rssi), scanner_name or "?", age)

    def _placeholders(self, reception: Reception | None = None) -> dict[str, str]:
        """Return what the confirmation steps show about the appliance."""
        assert self._address is not None
        assert self._candidate is not None
        rssi, scanner_name, age = self._reception() if reception is None else reception
        return {
            "name": self._candidate.title,
            "address": self._address,
            "rssi": rssi,
            "scanner": scanner_name,
            "age": age,
            "seconds": str(VERIFY_TIMEOUT),
        }

    @callback
    def _async_create(self) -> ConfigFlowResult:
        """Create the config entry for the selected appliance."""
        assert self._candidate is not None
        # Another flow may have added the appliance since this one last looked.
        self._abort_if_unique_id_configured()
        return self.async_create_entry(
            title=self._candidate.title, data=self._candidate.data
        )

    @callback
    def _async_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show how the appliance is received and offer to check whose it is."""
        assert self._candidate is not None
        if user_input is not None:
            # The answer to a plain confirmation. What was heard since it was
            # shown may allow a check by now, but the user asked to add the
            # appliance.
            return self._async_create()
        if self._candidate.verify_action is not None:
            # A menu is a choice. The flow may have been marked as one that
            # only needs a confirmation while the appliance type was unknown.
            self.context.pop("confirm_only", None)
            return self.async_show_menu(
                step_id="bluetooth_confirm",
                menu_options=["verify", "add"],
                description_placeholders=self._placeholders(),
            )
        # Nothing this appliance broadcasts can be changed on demand, or
        # nothing of it was understood yet, so there is no check to offer: a
        # plain confirmation.
        if MARKS_CONFIRM_ONLY:
            self._set_confirm_only()
        return self.async_show_form(
            step_id="bluetooth_confirm",
            description_placeholders=self._placeholders(),
        )

    async def async_step_bluetooth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the confirmation again, or take the answer to it."""
        assert self._candidate is not None
        candidate = self._candidate
        if user_input is None:
            if candidate.appliance.status is None:
                # No status frame has been heard since the appliance was
                # found, so nothing says what the user could operate. The
                # step is shown again now, maybe hours later: wait once more
                # before settling for a plain confirmation. Only briefly,
                # because the dialog stays empty meanwhile, every time it is
                # opened.
                await self._async_wait_for_details(REOPEN_WAIT_TIMEOUT)
            if candidate.title != self.context["title_placeholders"]["name"]:
                # What was heard since the step was last shown names the
                # appliance better.
                self.async_update_title_placeholders({"name": candidate.title})
        return self._async_confirm(user_input)

    async def async_step_add(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Add the appliance without checking whose it is."""
        return self._async_create()

    async def _async_wait_until_operated(self) -> bool:
        """Wait for the appliance to report that somebody operated it.

        The comparison starts from the state the appliance reported last, if
        that report is at most BASELINE_MAX_AGE seconds older than the check.
        The flow has followed the appliance since it found it, so normally
        there is such a report, and an owner who operates the appliance
        before its next status frame is received still passes. Otherwise the
        comparison starts from the first status frame of the check: a
        discovery can sit unconfirmed for days, and what was seen longer ago
        proves nothing about who is at the appliance now.
        """
        assert self._candidate is not None
        candidate = self._candidate
        heard_before = candidate.status_frames
        baseline: OperatedState | None = None
        if (
            candidate.status_time is not None
            and bluetooth.MONOTONIC_TIME() - candidate.status_time <= BASELINE_MAX_AGE
        ):
            baseline = operated_state(candidate.appliance)

        def _operated() -> bool:
            nonlocal baseline
            # Only a status frame that became the state of the appliance
            # since the check began can tell that it was operated.
            if candidate.status_frames == heard_before:
                return False
            if (state := operated_state(candidate.appliance)) is None:
                return False
            if baseline is None:
                baseline = state
                return False
            return state != baseline

        return await self._async_wait(_operated, VERIFY_TIMEOUT)

    async def async_step_verify(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask the user to operate the appliance and watch for the change."""
        assert self._candidate is not None
        if self._verify_task is None:
            # A background task: Home Assistant cancels it when it stops and
            # does not wait for it in the meantime.
            self._verify_task = self.hass.async_create_background_task(
                self._async_wait_until_operated(),
                "samsung_ble ownership check",
                eager_start=False,
            )
            self._verify_reception = self._reception()
        if not self._verify_task.done():
            # The reception is the one from the start of the check: a signal
            # strength that moves, or a reading that ages, would make every
            # request for this step look like a change of the flow.
            return self.async_show_progress(
                step_id="verify",
                progress_action=self._candidate.verify_action or "verify_refrigerator",
                progress_task=self._verify_task,
                description_placeholders=self._placeholders(self._verify_reception),
            )
        task, self._verify_task = self._verify_task, None
        operated = not task.cancelled() and task.exception() is None and task.result()
        return self.async_show_progress_done(
            next_step_id="verified" if operated else "verify_failed"
        )

    async def async_step_verified(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Add the appliance after it reported being operated."""
        return self._async_create()

    async def async_step_verify_failed(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Explain that nothing changed and let the user decide what to do."""
        return self.async_show_menu(
            step_id="verify_failed",
            menu_options=["verify", "add"],
            description_placeholders=self._placeholders(),
        )

    @callback
    @override
    def async_remove(self) -> None:
        """Stop listening when the flow ends: added, aborted or closed."""
        self._async_unfollow()
        if self._verify_task is not None and not self._verify_task.done():
            self._verify_task.cancel()

    async def _async_scan(self) -> None:
        """Collect the Samsung appliances that are currently advertising.

        Home Assistant only remembers the most recent advertisement of each
        device, which for an appliance may be an identity frame, a status
        frame or a bare scan response. Listening for a moment merges them, so
        every appliance is found and can be listed with a meaningful name.
        """
        for service_info in bluetooth.async_discovered_service_info(
            self.hass, connectable=False
        ):
            if SAMSUNG_COMPANY_ID in service_info.manufacturer_data:
                self._candidates.setdefault(service_info.address, _Candidate()).update(
                    service_info
                )

        @callback
        def _async_seen(
            service_info: BluetoothServiceInfoBleak, change: BluetoothChange
        ) -> None:
            self._candidates.setdefault(service_info.address, _Candidate()).update(
                service_info
            )

        cancel = bluetooth.async_register_callback(
            self.hass,
            _async_seen,
            BluetoothCallbackMatcher(
                manufacturer_id=SAMSUNG_COMPANY_ID, connectable=False
            ),
            BluetoothScanningMode.PASSIVE,
        )
        try:
            await asyncio.sleep(USER_SCAN_WINDOW)
        finally:
            cancel()

    @override
    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Let the user pick one of the appliances in range."""
        if user_input is not None:
            address = user_input[CONF_ADDRESS]
            await self.async_set_unique_id(address, raise_on_progress=False)
            self._abort_if_unique_id_configured()
            candidate = self._candidates[address]
            self._async_follow(address, candidate)
            if candidate.appliance.status is None:
                # The picker listened for a moment only, in which a scanner
                # that drops repeated advertisements may not have reported a
                # status frame. Without one there is no check to offer, so it
                # is waited for as long as a discovery waits.
                await self._async_wait_for_details(ADVERTISEMENT_WAIT_TIMEOUT)
                # The appliance may have been added by its discovery meanwhile.
                self._abort_if_unique_id_configured()
            self.context["title_placeholders"] = {"name": candidate.title}
            return self._async_confirm()

        await self._async_scan()
        configured = self._async_current_ids(include_ignore=False)
        # Strongest signal first: the user's own appliance is normally the
        # closest one.
        nearest_first = sorted(
            (
                (address, candidate)
                for address, candidate in self._candidates.items()
                if candidate.supported and address not in configured
            ),
            key=lambda item: -1000 if item[1].rssi is None else item[1].rssi,
            reverse=True,
        )
        if not nearest_first:
            return self.async_abort(reason="no_devices_found")
        choices = {
            address: f"{candidate.title} ({candidate.rssi} dBm, {address})"
            for address, candidate in nearest_first
        }
        return self.async_show_form(
            step_id="user",
            data_schema=probatio.Schema(
                {probatio.Required(CONF_ADDRESS): probatio.In(choices)}
            ),
        )
